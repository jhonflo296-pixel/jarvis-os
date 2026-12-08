package com.jarvisos.mobile.memory

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper

/**
 * Local persistent SQLite database inside the phone (`nova_mobile_memory.db`).
 * Preserves learned knowledge and recent conversations across app restarts
 * independently in Solo Celular mode, and tracks `synced` status for manual
 * laptop bridge synchronization.
 */
class NovaMemoryDb(context: Context) :
    SQLiteOpenHelper(context.applicationContext, DB_NAME, null, DB_VERSION) {

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                layer TEXT NOT NULL,
                mem_key TEXT NOT NULL UNIQUE,
                content TEXT NOT NULL,
                source TEXT NOT NULL,
                synced INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            )
            """.trimIndent(),
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS conversation_turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                speaker TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """.trimIndent(),
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        onCreate(db)
    }

    @Synchronized
    fun upsertMemory(
        key: String,
        content: String,
        layer: String = "semantic",
        source: String = "mobile",
        synced: Boolean = false,
    ): MobileMemoryRecord {
        val cleanKey = MemorySyncHelper.normalizeMemoryKey(key, content)
        val cleanContent = content.trim()
        val cleanLayer = layer.trim().ifEmpty { "semantic" }
        val cleanSource = source.trim().ifEmpty { "mobile" }
        val values = ContentValues().apply {
            put("layer", cleanLayer)
            put("mem_key", cleanKey)
            put("content", cleanContent)
            put("source", cleanSource)
            put("synced", if (synced) 1 else 0)
            put("updated_at", System.currentTimeMillis())
        }
        writableDatabase.insertWithOnConflict("memories", null, values, SQLiteDatabase.CONFLICT_REPLACE)
        return MobileMemoryRecord(
            key = cleanKey,
            content = cleanContent,
            layer = cleanLayer,
            source = cleanSource,
            synced = synced,
        )
    }

    @Synchronized
    fun queryMemories(query: String = "", limit: Int = 20): List<MobileMemoryRecord> {
        val cleanQ = query.trim().lowercase()
        val maxRows = limit.coerceIn(1, 200)
        val cursor = if (cleanQ.isEmpty()) {
            readableDatabase.rawQuery(
                "SELECT mem_key, content, layer, source, synced FROM memories ORDER BY updated_at DESC LIMIT ?",
                arrayOf(maxRows.toString()),
            )
        } else {
            val like = "%$cleanQ%"
            readableDatabase.rawQuery(
                """
                SELECT mem_key, content, layer, source, synced
                FROM memories
                WHERE lower(mem_key) LIKE ? OR lower(content) LIKE ?
                ORDER BY updated_at DESC
                LIMIT ?
                """.trimIndent(),
                arrayOf(like, like, maxRows.toString()),
            )
        }
        val out = mutableListOf<MobileMemoryRecord>()
        cursor.use { c ->
            while (c.moveToNext()) {
                out.add(
                    MobileMemoryRecord(
                        key = c.getString(0),
                        content = c.getString(1),
                        layer = c.getString(2),
                        source = c.getString(3),
                        synced = c.getInt(4) != 0,
                    ),
                )
            }
        }
        return out
    }

    @Synchronized
    fun allKeyContentMap(): Map<String, String> {
        val out = linkedMapOf<String, String>()
        readableDatabase.rawQuery("SELECT mem_key, content FROM memories", null).use { c ->
            while (c.moveToNext()) {
                out[c.getString(0)] = c.getString(1)
            }
        }
        return out
    }

    @Synchronized
    fun listUnsynced(limit: Int = 60): List<MobileMemoryRecord> {
        val maxRows = limit.coerceIn(1, 200)
        val out = mutableListOf<MobileMemoryRecord>()
        readableDatabase.rawQuery(
            "SELECT mem_key, content, layer, source, synced FROM memories WHERE synced = 0 ORDER BY updated_at ASC LIMIT ?",
            arrayOf(maxRows.toString()),
        ).use { c ->
            while (c.moveToNext()) {
                out.add(
                    MobileMemoryRecord(
                        key = c.getString(0),
                        content = c.getString(1),
                        layer = c.getString(2),
                        source = c.getString(3),
                        synced = c.getInt(4) != 0,
                    ),
                )
            }
        }
        return out
    }

    @Synchronized
    fun markSynced(keys: Collection<String>) {
        if (keys.isEmpty()) return
        val db = writableDatabase
        db.beginTransaction()
        try {
            val cv = ContentValues().apply { put("synced", 1) }
            for (k in keys) {
                db.update("memories", cv, "mem_key = ?", arrayOf(k))
            }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    @Synchronized
    fun countMemories(): Int {
        readableDatabase.rawQuery("SELECT COUNT(*) FROM memories", null).use { c ->
            return if (c.moveToFirst()) c.getInt(0) else 0
        }
    }

    @Synchronized
    fun appendTurn(speaker: String, content: String) {
        val cleanSpk = speaker.trim()
        val cleanTxt = content.trim()
        if (cleanSpk.isEmpty() || cleanTxt.isEmpty()) return
        val db = writableDatabase
        val cv = ContentValues().apply {
            put("speaker", cleanSpk)
            put("content", cleanTxt)
            put("created_at", System.currentTimeMillis())
        }
        db.insert("conversation_turns", null, cv)
        db.execSQL(
            """
            DELETE FROM conversation_turns
            WHERE id NOT IN (
                SELECT id FROM conversation_turns ORDER BY id DESC LIMIT 300
            )
            """.trimIndent(),
        )
    }

    @Synchronized
    fun recentTurns(limit: Int = 40): List<Pair<String, String>> {
        val maxRows = limit.coerceIn(1, 300)
        val rows = mutableListOf<Pair<String, String>>()
        readableDatabase.rawQuery(
            "SELECT speaker, content FROM conversation_turns ORDER BY id DESC LIMIT ?",
            arrayOf(maxRows.toString()),
        ).use { c ->
            while (c.moveToNext()) {
                rows.add(c.getString(0) to c.getString(1))
            }
        }
        rows.reverse()
        return rows
    }

    @Synchronized
    fun buildPromptContext(memoryLimit: Int = 12, turnLimit: Int = 6): String {
        val memories = queryMemories(limit = memoryLimit)
        val turns = recentTurns(limit = turnLimit)
        return MemorySyncHelper.formatMemoryPromptBlock(memories, turns)
    }

    companion object {
        private const val DB_NAME = "nova_mobile_memory.db"
        private const val DB_VERSION = 1
    }
}
