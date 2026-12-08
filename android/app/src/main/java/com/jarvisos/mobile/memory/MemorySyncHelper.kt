package com.jarvisos.mobile.memory

import org.json.JSONArray
import org.json.JSONObject
import java.text.Normalizer

data class MobileMemoryRecord(
    val key: String,
    val content: String,
    val layer: String = "semantic",
    val source: String = "mobile",
    val synced: Boolean = false,
)

/**
 * Pure JVM helpers for normalizing mobile memory keys, formatting Gemini Live
 * prompt context, and building/parsing manual laptop `/v1/memory` sync payloads.
 */
object MemorySyncHelper {
    fun normalizeMemoryKey(rawTopic: String, fallbackContent: String = ""): String {
        val seed = rawTopic.trim().ifEmpty { fallbackContent.trim().take(48) }
        val ascii = Normalizer.normalize(seed, Normalizer.Form.NFD)
            .replace(Regex("\\p{InCombiningDiacriticalMarks}+"), "")
            .lowercase()
            .replace(Regex("[^a-z0-9]+"), "_")
            .trim('_')
            .take(64)
        return ascii.ifEmpty { "nota_movil" }
    }

    fun buildPushMemoryPayload(record: MobileMemoryRecord): String {
        return JSONObject()
            .put("layer", record.layer.ifBlank { "semantic" })
            .put("key", record.key)
            .put("content", record.content)
            .toString()
    }

    fun parseLaptopMemoryList(rawJson: String): List<MobileMemoryRecord> {
        val clean = rawJson.trim()
        if (clean.isEmpty()) return emptyList()
        return try {
            val arr = JSONArray(clean)
            val out = mutableListOf<MobileMemoryRecord>()
            for (i in 0 until arr.length()) {
                val obj = arr.optJSONObject(i) ?: continue
                val key = obj.optString("key").trim()
                val content = obj.optString("content").trim()
                if (key.isEmpty() || content.isEmpty()) continue
                out.add(
                    MobileMemoryRecord(
                        key = key,
                        content = content,
                        layer = obj.optString("layer", "semantic").ifBlank { "semantic" },
                        source = "laptop",
                        synced = true,
                    ),
                )
            }
            out
        } catch (_: Throwable) {
            emptyList()
        }
    }

    fun dedupeIncomingMemories(
        existingByKey: Map<String, String>,
        incoming: List<MobileMemoryRecord>,
    ): List<MobileMemoryRecord> {
        val accepted = mutableListOf<MobileMemoryRecord>()
        val seenKeys = mutableSetOf<String>()
        for (rec in incoming) {
            val cleanKey = rec.key.trim()
            val cleanContent = rec.content.trim()
            if (cleanKey.isEmpty() || cleanContent.isEmpty()) continue
            if (!seenKeys.add(cleanKey)) continue
            val existing = existingByKey[cleanKey]?.trim()
            if (existing == null || existing != cleanContent) {
                accepted.add(rec.copy(key = cleanKey, content = cleanContent, synced = true))
            }
        }
        return accepted
    }

    fun formatMemoryPromptBlock(
        memories: List<MobileMemoryRecord>,
        recentTurns: List<Pair<String, String>>,
    ): String {
        val sb = StringBuilder()
        if (memories.isNotEmpty()) {
            sb.append("MEMORIA LOCAL PERMANENTE DEL CELULAR:\n")
            for (m in memories) {
                sb.append("- ").append(m.key).append(": ").append(m.content.take(180)).append('\n')
            }
        }
        if (recentTurns.isNotEmpty()) {
            sb.append("HISTORIAL RECIENTE PERSISTENTE:\n")
            for ((speaker, text) in recentTurns) {
                sb.append("- ").append(speaker).append(": ").append(text.take(160)).append('\n')
            }
        }
        return sb.toString().trim()
    }
}
