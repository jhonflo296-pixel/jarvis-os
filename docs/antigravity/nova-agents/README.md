# Nova Agents · Conversación de desarrollo

Antigravity guardó este hilo con el título **NOVA AGENT**. La conversación recoge peticiones, planes, pruebas e informes históricos. Para consultar el comportamiento de la aplicación, abre el [README del proyecto](../../../README.md).

**[Empezar a leer](lectura/01.md)** · [Última parte](lectura/27.md) · [Equipo de agentes](equipo/README.md) · [Código de v115](https://github.com/jhonflo296-pixel/jarvis-os/commit/841b7b40bbe2bbde147dea9219854e0c183cf788)

## Conversación principal

El hilo incluye 332 entradas del usuario, 389 respuestas con texto, 62 cierres de llamada y 84 planes presentados. Las intervenciones por voz conservan las marcas de tiempo originales. Los contextos de voz sucesivos pueden repetir frases. Las fechas de la tabla se expresan en UTC.

| Parte | Fecha | Pasos | Entradas del usuario | Respuestas |
|---|---|---|---:|---:|
| [01](lectura/01.md) | 2026-12-04 | 0–331 | 30 | 24 |
| [02](lectura/02.md) | 2026-12-05 | 333–787 | 18 | 20 |
| [03](lectura/03.md) | 2026-12-05 | 790–1584 | 18 | 20 |
| [04](lectura/04.md) | 2026-12-05 | 1610–2088 | 8 | 14 |
| [05](lectura/05.md) | 2026-12-06 | 2113–2486 | 10 | 14 |
| [06](lectura/06.md) | 2026-12-06 | 2495–3061 | 17 | 18 |
| [07](lectura/07.md) | 2026-12-06 | 3096–3704 | 20 | 27 |
| [08](lectura/08.md) | 2026-12-06 | 3713–4043 | 19 | 16 |
| [09](lectura/09.md) | 2026-12-06 | 4072–4753 | 16 | 31 |
| [10](lectura/10.md) | 2026-12-06 | 4754–5164 | 17 | 18 |
| [11](lectura/11.md) | 2026-12-07 | 5165–5415 | 4 | 7 |
| [12](lectura/12.md) | 2026-12-08 | 5416–5803 | 12 | 16 |
| [13](lectura/13.md) | 2026-12-09 | 5804–6328 | 11 | 21 |
| [14](lectura/14.md) | 2026-12-09 | 6331–6412 | 1 | 4 |
| [15](lectura/15.md) | 2026-12-12 | 6413–6660 | 7 | 10 |
| [16](lectura/16.md) | 2026-12-13 | 6701–6917 | 7 | 10 |
| [17](lectura/17.md) | 2026-12-16 | 6918–7616 | 11 | 23 |
| [18](lectura/18.md) | 2026-12-17 | 7617–7684 | 3 | 2 |
| [19](lectura/19.md) | 2026-12-20 | 7685–8212 | 14 | 17 |
| [20](lectura/20.md) | 2026-12-20 | 8248–8351 | 7 | 7 |
| [21](lectura/21.md) | 2026-12-21 | 8352–8813 | 6 | 14 |
| [22](lectura/22.md) | 2026-12-22 | 8814–9209 | 11 | 11 |
| [23](lectura/23.md) | 2026-12-25 | 9210–9222 | 2 | 1 |
| [24](lectura/24.md) | 2026-12-28 | 9223–9668 | 19 | 22 |
| [25](lectura/25.md) | 2026-12-28 | 9669–9756 | 10 | 3 |
| [26](lectura/26.md) | 2026-12-29 | 9762–10165 | 19 | 15 |
| [27](lectura/27.md) | 2026-12-30 | 10182–10280 | 15 | 4 |

## Alcance del archivo

- El [hilo principal](principal.jsonl) conserva el texto en orden de paso. La lectura en Markdown presenta los mismos mensajes y simplifica los enlaces a archivos locales.
- Los 121 subagentes tienen un [índice propio](equipo/README.md), con 203 intervenciones y 424 entradas en el tablero de coordinación.
- El [índice de cobertura](indice.json) compara cada registro de Antigravity con su base de pasos. Se comprobaron las entradas del usuario y las respuestas del modelo de cada conversación. En las bases aparecen además 21 eventos de error y 2 de herramienta sin detalle en los archivos de texto. Se conservan sus posiciones.
- [Pasos](pasos.jsonl) cubre los 25135 eventos de todas las conversaciones. Cada fila contiene origen, número de paso, fecha, tipo, estado, nombres de herramientas y tipos de adjunto, en ese orden.
- Se conservan la [auditoría de pantalla](material/auditoria_nova_vs_skydive.md) y el [prototipo de interfaz en texto](material/jarvis_atom_hud.html.txt) del hilo original.

## Privacidad y fidelidad

Los pasos 8033 y 8090 incluyen transcripciones automáticas locales de notas de voz. Pueden contener errores. Se señalan los 6 mensajes que solo incluían una imagen. La exportación conserva la referencia al tipo de adjunto sin incorporar los archivos multimedia originales.

Los corchetes señalan sustituciones de datos de acceso, identificadores personales, rutas de equipo y otros valores privados. El archivo excluye las bases originales, el razonamiento interno, los mensajes técnicos del sistema, las llamadas con argumentos y las salidas brutas de las herramientas. Los planes, informes, mensajes de coordinación y conversaciones de voz se conservaron por separado del registro técnico.

El intervalo registrado va de 2026-12-04 21:23:47 UTC a 2026-12-30 01:49:35 UTC. El identificador del hilo es `05248e03-aa33-409e-bf6a-fd6d0192a491`.
