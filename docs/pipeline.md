# btcedu Pipeline — Aufbau & KI-Einsatz

## Projektbeschreibung

**btcedu** ist eine weitgehend automatisierte Content-Pipeline, die fremdsprachige
Nachrichten- und Bildungsinhalte in fertige, muttersprachliche YouTube-Videos
umwandelt. Aus einer Quell-Sendung (Video + Audio) entsteht mit gezielten
QA- und Freigabegates ein neues Video mit übersetztem, neutralisiertem Skript,
KI-generierten Bildern, synthetischer Sprachausgabe und fertigem Schnitt.

Der Betrieb läuft auf einem **Raspberry Pi** (Python 3.12, Click-CLI +
Flask-Web-Dashboard, SQLite) und wird über **systemd-Timer** getaktet; die
Bild-, Sprach- und Text-KI wird über externe APIs bzw. die Copilot CLI
angebunden. Die Architektur ist **profilbasiert**: ein YAML-Profil beschreibt
Quelle, Sprachen, Register, Bild-/Stimmen-Einstellungen und Veröffentlichungs­
regeln, sodass sich neue Kanäle/Formate ohne Codeänderung ergänzen lassen.

Das derzeit aktive Profil ist **`tagesschau_tr`**: deutsche *tagesschau*-
Sendungen → neutrale türkische Nachrichten-Videos.

## Ziel

- **Automatisierung:** Aus einer Quell-Sendung ohne Handarbeit ein
  veröffentlichungsreifes Video erzeugen — von Transkription bis Schnitt.
- **Sprachliche & inhaltliche Qualität:** Fachgerechte DE→TR-Übersetzung im
  formalen Nachrichten-Register, mit kultureller Adaption, Neutralisierung
  (Entfernen von Moderator/Intro/Outro) und einer **unabhängigen KI-QA**
  (anderes Modell als der Produzent) als Cross-Check gegen systematische Fehler.
- **Sicherheit & Kontrolle:** Kostenobergrenze pro Episode, idempotente Stages,
  robuste Retries — und ein bewusster **Stopp vor dem YouTube-Upload** für die
  finale menschliche Endkontrolle.
- **Skalierbarkeit:** Über zusätzliche Profile auf weitere Sprachen, Quellen und
  Themen (z. B. Bitcoin-Bildung, der ursprüngliche Anwendungsfall) erweiterbar.

---

Vollständige, aus dem Code verifizierte Beschreibung der Verarbeitungspipeline
für das aktive Profil **`tagesschau_tr`** (Deutsch → Türkisch, `pipeline_version=2`).
Stand: 2026-07.

**Zweck:** Deutsche *tagesschau*-Nachrichtensendungen automatisch in neutrale
türkische YouTube-Videos umwandeln.

**Trigger:** systemd-Timer alle 10 Minuten →
`btcedu run-latest --profile tagesschau_tr --all-channels`. Greift die neueste
20:00-Uhr-Sendung (bzw. „100 Sekunden") anhand eines Titel-Regex
(`title_include` im Profil).

---

## Ablauf & KI-Einsatz pro Stage

YouTube-Downloads benötigen `yt-dlp[default]>=2026.12.12` inklusive EJS-Solver
und Node.js >=22 im PATH. Audio- und Video-Download aktivieren Node explizit
mit `--js-runtimes node`. Ein HTTP 403 beim Mediendownload kann durch einen
veralteten Extractor oder fehlende JavaScript-Challenge-Unterstützung entstehen;
die generische Meldung „Invalid API key“ belegt hier keinen ungültigen API-Schlüssel.

| #  | Stage              | KI?  | Modell                                   | Aufgabe |
|----|--------------------|------|------------------------------------------|---------|
| 1  | **download**       | –    | –                                        | yt-dlp lädt Quellvideo + Audio |
| 2  | **transcribe**     | ✅   | **OpenAI Whisper `whisper-1`** (DE, konfigurierbar) | Audio → strukturiertes Transkript mit Segmenten, Zeitstempeln und Legacy-Textdateien |
| 3  | **transcript_analyze** | – | Deterministische Heuristiken              | Markiert konservativ verdächtige ASR-Segmente; keine externe API |
| 4  | **transcript_verify** | ✅ | **OpenAI `gpt-4o-mini-transcribe`**, bei verbrauchtem Guthaben lokal **faster-whisper `small`** | Transkribiert nur verdächtige, zusammengeführte Audioausschnitte erneut und vergleicht kritische Fakten deterministisch |
| 5  | **correct**        | ✅   | **Claude Sonnet 4.5** (via Copilot CLI)  | Sichere segmentweise ASR-Korrektur als validiertes JSON; keine freie Rekonstruktion. Riskante Faktenänderungen werden deterministisch verworfen |
| 6  | **transcript_qa**  | –    | Deterministische Regeln                  | Bewertet dauerhaft Namen-, Zahlen-, Datums-, Negations-, Opferzahl-, Ergebnis- und Rollenunsicherheiten als GREEN/YELLOW/RED |
| 7  | review_gate_transcript_qa | – | –                                     | Setzt bei kritischen oder zu vielen schweren Findings einen blockierenden ReviewTask; Freigabe oder Änderungen anfordern |
| 8  | review_gate_1      | –    | –                                        | Korrektur-Review; für das Profil regulär Auto-approve |
| 9  | **segment**        | ✅   | **Claude Sonnet 4.5**                    | Zerlegt die Sendung ohne Zusammenfassung in ein StoryDocument; jede Story verweist vollständig auf stabile Transkript-Segment-IDs und übernimmt Zeitstempel/Unsicherheit |
| 10 | **translate**      | ✅   | **Claude Sonnet 4.5**                    | Strukturierte DE→TR-Ausgabe pro Story; IDs/Reihenfolge bleiben stabil, Zahlen/Daten/Sportergebnisse werden deterministisch geschützt, Auslassungen unsicherer Details werden protokolliert |
| 11 | **adapt**          | ✅   | **Claude Sonnet 4.5**                    | `conditional`: nur Stories mit konkretem Bedarf werden adaptiert; erlaubte Operationen sind begrenzt und Namen/Zahlen/Daten/Story-IDs bleiben geschützt |
| 12 | review_gate_2      | ✅   | Python-Prüfer, danach **GPT-5.6 Sol** (via Copilot CLI) | Zuerst deterministische Translation-QA ohne API-Kosten; danach unabhängige LLM-Zweitmeinung TR vs. DE-Quelle. Findings fließen beim Re-Run in translate/adapt zurück |
| 13 | **chapterize**     | ✅   | **Claude Sonnet 4.5**                    | Erzeugt ChapterDocument: Kapitel, Narrationstext, Visual-Vorgaben, Overlays |
| 14 | **frameextract**   | –    | ffmpeg                                   | Keyframes aus dem Quellvideo |
| 15 | **imagegen**       | ✅   | **Ideogram / Flux, Pexels-Fallback** | Generiert pro Kapitel ein Bild; bei einem permanenten Providerfehler wird ein attribuiertes Pexels-Stockbild verwendet |
| 16 | review_gate_stock  | –    | –                                        | Auto-approve |
| 17 | **tts**            | ✅   | **ElevenLabs `eleven_multilingual_v2`**, Stimme „Nazlı Yeni" (Profil `tts.voices`) | Türkische Sprachsynthese pro Kapitel |
| 18 | **anchorgen**      | (✅) | **D-ID** (Talking-Head)                  | Avatar-Video — **aktuell No-Op** (kein D-ID-Key gesetzt) |
| 19 | **render**         | –    | ffmpeg                                   | Video-Zusammenbau (Bilder + TTS + Ticker + Musik). Pi = Software-Encoding |
| 20 | review_gate_3      | –    | –                                        | Auto-approve |
| 21 | **publish**        | –    | YouTube API                              | `auto_publish: false` → **stoppt vor dem Upload** (manuelle Endkontrolle) |

---

## Modell-Zusammenfassung

- **OpenAI Whisper `whisper-1`** → Transkription (Stage 2; Provider und Modell
  sind konfigurierbar)
- **Deterministische Heuristiken** → Transkriptanalyse (Stage 3, keine KI/API)
- **OpenAI `gpt-4o-mini-transcribe`** → selektive Zweittranskription
  verdächtiger Audioausschnitte (Stage 4)
- **faster-whisper `small`** → lokaler, profilgesteuerter
  `transcription.secondary.fallback` ausschließlich bei permanent erschöpftem
  OpenAI-Guthaben. Bereits geprüfte Clips behalten Kosten und Modellzuordnung;
  weitere Clips verwenden den Fallback. Dasselbe tatsächliche Provider/Modell
  wie im Primärtranskript ist ausgeschlossen (lokal/GitHub zählen als derselbe
  faster-whisper-Provider). Authentifizierungsfehler, normale Rate-Limits und
  Fallback-Fehler stoppen weiterhin die Stage; alle Prüfgrenzen bleiben aktiv.
- **Claude Sonnet 5** (über Copilot CLI, `llm_provider=copilot_cli`) →
  correct, segment, translate, adapt, chapterize (Stages 5, 9, 10, 11, 13) —
  das **inhaltliche Kernmodell**
- **Deterministische Transcript-QA** → blockierender Faktenrisiko-Check
  (Stages 6–7, keine externe API)
- **GPT-5.6 Sol** (über Copilot CLI) → QA-Zweitmeinung (Stage 12) — bewusst ein
  **anderes** Modell als der Produzent, damit es dessen systematische Fehler
  unabhängig erkennt (Cross-Check)
- **Ideogram / Flux** → primäre Bildgenerierung; **Pexels** → terminaler
  Stockbild-Fallback (Stage 15)
- **ElevenLabs multilingual v2** (Stimme „Nazlı Yeni", Profil `tts.voices`) → TTS (Stage 15)
- **D-ID** → Avatar (Stage 16, deaktiviert)

---

## Wichtige Design-Hinweise

- **Konfig-Präzedenz:** Das Profil (`btcedu/profiles/tagesschau_tr.yaml`)
  überschreibt die `.env`. Imagegen verwendet für dieses Profil generatives
  Flux-/Ideogram-Routing und fällt bei Providerfehlern auf Pexels zurück;
  Gemini-Frame-Editing ist inaktiv.
  Pexels-Suchen wiederholen Timeouts und Verbindungsfehler innerhalb von maximal
  drei Versuchen (2 s / 4 s Wartezeit). Scheitert auch der Fallback, meldet
  Imagegen dessen letzten Fehler statt des vorherigen Flux-/Ideogram-Fehlers.
  Liefert die Fallback-Suche kein unbenutztes Foto, versucht Imagegen dieselben
  führenden Suchbegriffe mit vier, dann zwei Wörtern (maximal drei Suchanfragen).
  Bereits verwendete Fotos bleiben ausgeschlossen; das Manifest dokumentiert
  die erfolgreiche Suchanfrage. Providerfehler werden nicht als leere Treffer
  behandelt. Bleiben alle Suchen erfolglos, schlägt die Stage weiterhin fehl.
- **Kostenschutz:** Guard pro Episode (`max_episode_cost_usd`, Default $10).
- **Robustheit:** Refusal-Retry (leerer/verweigerter LLM-Output → Reframe-Retry
  → Anthropic-Fallback), JSON-Korrektur-Retry (z. B. bei fehlerhaftem
  Chapterize-JSON), plus Pipeline-Level-Retry.
- **Idempotenz:** Jede Stage hat SHA-256-Provenance; unveränderte Inputs werden
  übersprungen. Upstream-Änderungen setzen `.stale`-Marker
  (Cascade-Invalidierung).
- **Sichere Korrektur:** Neben `transcript.corrected.de.txt` entsteht
  `transcript.corrected.structured.de.json` mit Segment-IDs, Zeitstempeln,
  Original-/Korrekturtext, Status, Severity, Flags und Verification-IDs.
  Ungültige JSON-Ausgabe wird einmal erneut angefordert; ein Freitext-Fallback
  existiert nicht.
- **Transcript-QA-Gate:** `transcript_qa.json` bleibt als Audit-Artefakt erhalten.
  Kritische ungeklärte Fakten blockieren vor Segmentierung/Übersetzung und sind
  im CLI, QA-Reiter und bestehenden Review-Workflow prüfbar.
- **Story-Inventar:** `stories.json` enthält weiterhin die bisherigen Felder und
  zusätzlich `source_segment_ids`, Quelltext, Start-/Endzeit,
  `source_confidence` und `source_flags`. Bei strukturiertem Transkript muss
  jedes Segment genau einmal und in Quellreihenfolge abgedeckt sein. Alte
  Story-Dateien ohne diese Felder bleiben lesbar.
- **Strukturierte Übersetzung:** `stories_translated.json` führt Story-ID,
  Segment-IDs, Übersetzer-Flags, ausgelassene unsichere Details und verwendete
  Glossarbegriffe fort. `transcript.tr.txt` bleibt als Legacy-Artefakt bestehen.
- **Deterministische Translation-QA:** `translation_qa.json` vergleicht vor der
  LLM-QA pro Story die Vollständigkeit und Reihenfolge sowie Zahlen, Daten,
  Uhrzeiten, Ergebnisse, Geld, Temperaturen, Opfer-/Verletztenzahlen,
  geschützte Glossarbegriffe, konservative Entitäten, Negationen, Chronologie
  und Wetterregion-Zuordnungen. Das gemeinsame Finding-Schema enthält
  `qa-NNNN`, Story-/Segmentbezug, Severity, Quell-/Zielauszug, erforderliche
  Aktion und Bearbeitungsstatus. Kosten und PipelineRun-Kosten sind immer 0.
- **QA-Reihenfolge:** `btcedu translation-qa --episode-id ID` führt nur die
  deterministischen Prüfer aus. `generate_qa_review()` startet das externe
  QA-Modell erst, nachdem diese Vorprüfung erfolgreich ausgeführt oder wegen
  fehlender Story-Artefakte explizit übersprungen wurde.
- **Begrenzte Adaption:** Für `tagesschau_tr` ist Adaption nicht deaktiviert,
  sondern bewusst auf `mode: conditional` gesetzt. Nur konkret benötigte
  Operationen (`anchor_unify`, Institutionserklärung, lokale Relevanz,
  Registerpolitur) sind erlaubt. Die Erkennung von Sprecherwechseln prüft neben
  dem türkischen Text auch deutsche Ich-/Wir-Marker im Original, damit implizite
  türkische Verbformen die `anchor_unify`-Auswahl nicht umgehen.
  `stories_adapted.json` erhält pro Story den
  adaptierten Text und die tatsächlich angewandten Operationen;
  `script.adapted.tr.md` bleibt für bestehende Downstream-Stages erhalten.
- **Narration-Lock:** Bei GREEN speichert das Translation-QA-Gate den SHA-256
  der freigegebenen türkischen Narration. Chapterize darf den Text nur in
  Kapitel zerlegen und technisch normalisieren; jede inhaltliche Abweichung
  erzeugt einen Fehler und blockiert die weitere Produktion.
- **QA-Freigabe beim Publish:** Eine aktuelle, artefaktgebundene
  `translation_qa`-Freigabe gilt sowohl für ein nicht-grünes Gate als auch für
  dessen offene kritische Findings. Die Findings bleiben im Audit unverändert.
  Änderungen an Gate oder Narration entwerten die Freigabe; eine Render- oder
  Publish-Freigabe allein ersetzt sie nicht.
- **QA-Feedback-Loop:** Die QA-Findings von Stage 12 werden beim nächsten Lauf in
  translate/adapt als Korrekturvorgabe injiziert → iterative Selbstkorrektur.
  Auslösbar über zwei Buttons im QA-Reiter der Web-UI
  („Restart Translate + Adapt" bzw. „Restart All").
- **Automatik mit Sicherheitsstopps:** Reguläre Profil-Reviews sind
  auto-approved. Ein blockierendes Transcript-QA-Finding wird jedoch nicht
  automatisch freigegeben. Zusätzlich stoppt die Pipeline bewusst **vor dem
  YouTube-Upload**.

---

## Bekannte Limitierung

Die Zweittranskription prüft nur markierte Ausschnitte und entscheidet
deterministisch über klar messbare Abweichungen. Freie semantische
Umformulierungen, einzelne Eigennamen und komplexe Rollenwechsel können deshalb
weiterhin eine menschliche Prüfung benötigen. Die Übersetzungs-QA (Stage 12) prüft das
türkische Skript weiterhin gegen das **korrigierte deutsche Transkript**.
Die neuen Übersetzungs- und Adaptionsguards erkennen absichtlich nur
hochkonfidente Änderungen (z. B. Zahlen, Datumswerte, zentrale Sportbegriffe
und entfernte Eigennamen); sie ersetzen keine vollständige semantische
Translation-QA.
