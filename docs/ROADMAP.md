# ALMANYA24 – Fahrplan zum profitablen Nachrichtenkanal

**Dies ist die einzige verbindliche Planungsdatei.** Ältere Pläne (Abschnitt
„Einordnung älterer Pläne") sind Hintergrund, nicht Arbeitsauftrag.

## So arbeitest du mit dieser Datei

- Frage den Agenten: *„Wo stehen wir mit der Planung?"* oder *„Wie machen wir
  weiter?"* – der Agent liest diese Datei, nennt den Abschnitt
  **Nächste Schritte** und arbeitet den obersten offenen Punkt ab.
- Nach jedem erledigten Punkt: Kästchen abhaken, **Statuslog** ergänzen
  (Datum, was, Beleg), **Nächste Schritte** neu setzen. Zahlen nur mit Quelle
  (Datenbank, Log, Befehl) eintragen.
- Entscheidungen, die nur du treffen kannst, stehen unter
  **Offene Entscheidungen**. Ein Agent trifft sie nicht stillschweigend.

## Ziel

Täglich nach der 20-Uhr-tagesschau eine professionelle türkischsprachige
Nachrichtensendung mit KI-Moderatorin auf YouTube veröffentlichen, ergänzt um
Shorts und eine Nachrichten-Website aus denselben Daten – mit Einnahmen über
den laufenden Kosten.

| Kennzahl | Ziel |
|---|---|
| Video öffentlich | täglich, spätestens 21:30 Uhr |
| Zuschauer nach 30 Sekunden | ≥ 70 % |
| Klickrate Vorschaubild | ≥ 5 % |
| Laufende Kosten | ≤ 300 USD/Monat bis zur Monetarisierung |
| YouTube-Partnerprogramm | Schwellen erreicht und Antrag gestellt |
| Website | öffentlich, indexiert, mit Impressum |

## Ist-Stand (geprüft am 2026-11-12)

| Bereich | Befund | Beleg |
|---|---|---|
| Videopipeline | Läuft täglich und stabil: 10 von 10 Folgen seit 2026-11-02 fertig, keine offenen Fehler | `pipeline_runs`, `episodes` |
| Fertigstellung | 21:37–22:42 Uhr (Ziel 21:30 nie erreicht). Größte Posten: TTS ⌀ 28 min, Render ⌀ 25 min | `pipeline_runs` |
| Kosten pro Folge | ≈ 3,30 USD erfasst; davon TTS ≈ 3,00, Bilder ≈ 0,16. Textmodelle über Copilot CLI: 0 USD **erfasst**, nicht kostenlos | `pipeline_runs.estimated_cost_usd` |
| **YouTube** | **Noch kein einziges Video hochgeladen.** 10 Folgen warten auf die Freigabe `publish`; `publish_jobs` ist leer | `review_tasks`, `publish_jobs` |
| YouTube-Zugang | Ziel `test` ohne Zugangsdaten (`data/youtube/test/credentials.json` fehlt), Kanal-ID leer, `auto_publish: false` | `btcedu youtube-status` |
| Avatar | Code fertig, `anchor-readiness`: **BLOCKED** (4 Befunde: keine echten HeyGen-Look-IDs, kein Studio-Manifest, keine Rechte-Datei, Hinweistext) | `btcedu anchor-readiness --profile tagesschau_tr` |
| Avatar-Typ | Profil steht auf `digital_twin`, Entscheidung vom 2026-10-12 war Stock-Avatar. Die Unterscheidung ist im Code noch nicht umgesetzt | `profiles/tagesschau_tr.yaml`, `growth-plan` |
| Newsroom | Läuft täglich (22:30) nur in der Entwicklungsvorschau: 200 Artikel in `data/almanya24-preview/current-news.sqlite`, Produktions-DB leer | `almanya24-daily.service` |
| Website | Nur `https://sahimi.app/almanya24-dev/` (noindex). Keine Produktionsdomain, kein Impressum, keine Werbung | `ABNAHME.md` |
| Remote-Render | 11 Fehlschläge in 30 Tagen („Dispatched run … did not appear within 120s"); der lokale Ersatz greift, kostet aber Zeit | `pipeline_runs` |
| Textmodelle | Nahezu alles über `copilot_cli` (gpt-6.1-sol, claude-opus-5.5) | Profil, `almanya24_editorial.yaml` |
| Shorts/Reels, Vorschaubilder, YouTube-Statistik | nicht vorhanden bzw. nicht in der Pipeline | Code-Suche |

## Bewertung

### Was gut ist

- Die Pipeline ist technisch weit: Ingest aus dem lokalen Rekorder,
  mehrstufige Transkript- und Übersetzungsprüfung, deterministische Wetter-
  und Kartengrafiken, Lautheitsnormalisierung, Idempotenz, Kostenbremse.
- Bild- und Grafikpaket (Rundown, Themenleiste, Ortskarte, Ken Burns, freie
  Fotos) ist für einen Nachrichtensender angemessen.
- Der Newsroom arbeitet mit Belegen, Quellenprüfung und Lizenzprüfung – das ist
  journalistisch und rechtlich das wertvollste Bauteil des Projekts.

### Probleme (nach Wirkung sortiert)

1. **Es wird nichts veröffentlicht.** Ohne Uploads gibt es weder Zuschauer
   noch Daten noch Einnahmen. Das ist der eigentliche Engpass, nicht die
   Technik.
2. **Rechte- und Monetarisierungsrisiko der ARD-Übersetzung.** Die Fakten einer
   Meldung sind frei, der Sendetext der tagesschau ist geschützt. Eine
   KI-gesprochene Übersetzung fremder Sendungen ist außerdem ein typischer
   Ablehnungsgrund im YouTube-Partnerprogramm (Richtlinien zu
   wiederverwendeten bzw. nicht authentischen, massenhaft erzeugten Inhalten).
   Das Risiko wurde am 2026-10-12 bewusst akzeptiert. Für die Monetarisierung
   empfehle ich, die Entscheidung neu zu treffen (siehe E1).
3. **Abhängigkeit von der Copilot CLI im Produktionsbetrieb.** Copilot ist als
   Entwicklerwerkzeug lizenziert. Der Dauerbetrieb eines kommerziellen
   Medienprodukts darüber ist vertraglich unsicher. Dazu kommen technische
   Mängel: Verweigerungen („I'm GitHub Copilot CLI"), Zensurmarker `******`,
   Heap-Abstürze, keine Kostentransparenz und bis 2026-11-12 über 9.000
   gespeicherte Sessions.
4. **Zu spät.** Fertig ab 21:37 Uhr, oft erst gegen 22:30 Uhr. Die Zielgruppe
   schaut am Abend, Konkurrenz (z. B. DW Türkçe) ist schneller.
5. **Avatar blockiert** durch Dinge, die nur du liefern kannst (HeyGen-Zugang,
   Look-Auswahl, Studio-Freigabe, Rechte-Datei).
6. **Kein Wachstumskreislauf:** keine Shorts, keine Vorschaubilder in der
   Pipeline, keine YouTube-Statistik.
7. **Website nur als Vorschau**, keine Rechtstexte, keine Verlinkung mit dem
   Kanal.

## Modelle und Anbieter

| Aufgabe | Heute | Bewertung | Empfehlung |
|---|---|---|---|
| Transkription | OpenAI `whisper-1`, Fallback faster-whisper; Gegenprobe `gpt-4o-mini-transcribe` | gut, günstig | Mit `btcedu regression-run` 3 Folgen gegen `gpt-4o-transcribe` vergleichen; nur wechseln, wenn die Korrekturstufe messbar weniger ändern muss |
| Übersetzung, Adaption, QA | `copilot_cli` | qualitativ stark, betrieblich riskant (Problem 3) | Produktionspfad auf direkte API (Anthropic oder OpenAI, Schlüssel vorhanden) mit Kostenerfassung umstellen; Copilot nur noch als unabhängige Zweitmeinung oder in der Entwicklung. Erwartung: ca. 1–2 USD pro Folge, per Messlauf bestätigen |
| Bilder | Flux/Ideogram, freie Fotos, Pexels | gut, 0,16 USD/Folge | so lassen |
| Sprachausgabe | ElevenLabs `eleven_multilingual_v2` | beste Qualität, aber 90 % der Kosten und 28 min Laufzeit | Zuerst parallelisieren (Zeit). Dann Hörprobe gegen ElevenLabs Flash/Turbo (günstiger, schneller); Stimme ist Markenbestandteil, daher nur bei gleicher Wirkung wechseln |
| Avatar | HeyGen Avatar III, als `digital_twin` konfiguriert | Code fertig; HeyGen bleibt die richtige Wahl, weil die Integration darauf gebaut ist | siehe unten |

### Avatar mit HeyGen – Optionen

| Option | Vorteil | Nachteil |
|---|---|---|
| A. Stock-Avatar | sofort verfügbar, keine Einwilligung | nicht exklusiv: dasselbe Gesicht nutzen andere Kanäle; schwächt Marke und Vertrauen |
| B. Eigene, frei erfundene Moderatorin (Bild selbst erzeugen, in HeyGen als Photo-Avatar) | exklusives Markengesicht, keine reale Person | Lizenz- und Nutzungsbedingungen von HeyGen und Bildmodell für kommerzielle Nutzung prüfen; Qualität vorab testen |
| C. Digitaler Zwilling einer echten Sprecherin | höchste Glaubwürdigkeit | Vertrag, Einwilligung, laufende Kosten |

**Empfehlung:** Mit A einen Pilot über 3 Folgen fahren und messen, ob die
Zuschauerbindung steigt. Gleichzeitig B als dauerhaftes Markengesicht
vorbereiten. Lippensynchron zur vorhandenen ElevenLabs-Stimme bleibt der Weg
(HeyGen animiert nur). Kosten laut Profil 1 USD pro Avatarminute, bei
35–45 % Bildanteil etwa 3–5 USD pro Sendung.

## Wirtschaftlichkeit (Annahmen, mit echten Daten ersetzen)

- Laufende Kosten heute ≈ 100 USD/Monat; mit Avatar und direkter API
  ≈ 250–320 USD/Monat.
- Bei einem angenommenen Erlös von 2–4 USD je 1.000 Aufrufe (türkischsprachig,
  Zuschauer überwiegend in Deutschland) braucht die Kostendeckung grob
  75.000–150.000 Aufrufe im Monat, also 2.500–5.000 pro Tag.
- Werbeeinnahmen setzen die Aufnahme ins Partnerprogramm voraus (aktuelle
  Schwellen vor dem Antrag prüfen; bisher u. a. 1.000 Abonnenten plus
  4.000 Wiedergabestunden in 12 Monaten).
- Schneller erreichbar: **Sponsoring** durch Unternehmen mit türkischsprachiger
  Kundschaft in Deutschland, ein lokaler Sponsor kann die Kosten allein decken.
  Danach Kanalmitgliedschaften und Werbung auf der Website.
- **Inhaltliche Positionierung:** Nicht nur übersetzen, sondern einordnen –
  „Almanya'daki Türkler için ne anlama geliyor?" (Aufenthalt, Rente,
  Kindergeld, Steuern, Behörden). Das unterscheidet von DW Türkçe und stärkt
  Eigenständigkeit gegenüber der Quelle.

## Meilensteine und Aufgaben

Verantwortlich: **Du** = Betreiber, **Agent** = Umsetzung im Repository.

### M0 – Fundament (Agent)

- [x] Copilot-CLI-Sessions der Pipeline nicht mehr speichern (Commit `999f4fd`)
- [x] Anleitungsdateien der Agents geprüft und korrigiert (2026-11-12)
- [x] Dieser Fahrplan angelegt
- [x] Agententeam unter `.github/agents/` und Fahrplanseite `/roadmap` im Dashboard angelegt
- [x] **Agent + Du:** Commits pushen und mit `./run.sh` ausrollen (nach Freigabe)
- [x] **Agent:** Chat mit dem Koordinator im Dashboard (Seite „Fahrplan“)
- [x] **Agent:** Koordinator über WhatsApp (Selbst-Chat), mit Gedächtnis, Warteschlange und Live-Anzeige der Agenten; automatische Fehlermeldungen per WhatsApp abgeschaltet
- [x] **Du:** WhatsApp neu verknüpfen (Dashboard → WhatsApp → QR-Code scannen) und den WhatsApp-Dienst neu starten: `sudo systemctl restart whatsapp`
- [x] **Agent:** Remote-Render-Fehler „did not appear within 120s" beheben (Workflow auf dem Ziel-Ref, Wartezeit, Fehlerbild)

### M1 – Erste Veröffentlichung (größter Hebel)

- [x] **Du:** YouTube-Kanal als Brand-Konto anlegen (Name, Logo, Banner, Beschreibung, Impressum-Link) – Runbook `docs/runbooks/youtube-test-environment.md`
- [x] **Du:** Google-Cloud-Projekt, YouTube Data API v3, OAuth-Zustimmungsbildschirm. Im Status „Testing" laufen Freigaben nach 7 Tagen ab – für den Dauerbetrieb auf „In production" stellen
- [x] **Du:** `btcedu youtube-auth --target production` ausführen; Kanal-ID in `.env` eintragen
- [ ] ~~**Du:** YouTube-API-Prüfung („Audit and Quota Extension") beantragen~~ – *zurückgestellt (04.12.): Upload läuft über die eigenen Studio-Skripte; der Antrag läuft weiter, aber nichts wartet mehr darauf*
- [x] **Agent:** Upload kennzeichnet KI-Inhalte (`status.containsSyntheticMedia`) und schreibt den KI-Hinweis in die Beschreibung
- [x] **Agent + Du:** Eine Folge mit `btcedu publish --episode-id … --target production --privacy unlisted` hochladen und prüfen
- [x] **Du:** Danach `auto_publish: true` und Ziel `production` freigeben (zunächst `unlisted`, nach einer Woche `public`)
- [x] **Agent:** Upload über YouTube Studio im Browser (`upload_method: studio`), solange das
  API-Kontingent 0 ist; Sichtbarkeit neuer Uploads per Dashboard-Schalter „YouTube"
- [x] **Agent:** Automatische Freigabe der Übersetzung abgesichert – *03.12.: ein „hold" der
  Adjudikation lässt die Pipeline weiterlaufen, die Folge wartet aber auf die Publish-Freigabe
  (Urteil per Hash an das Gate gebunden); vom Adjudikator bestätigte Befunde werden vorher
  gezielt nachübersetzt (Budget `max_automatic_retries`); Adjudikator sieht die ganze
  Erzählung (bisher bei 12 000 Zeichen abgeschnitten); Transkriptfehler nur in Vor-/Abspann
  blockieren nicht; Übersetzungsregeln für Landesbehörden, Referentenentwurf, abschlagsfreie
  Rente*

### M2 – Rechtliche und strategische Absicherung

- [ ] **Du:** Einmalige Beratung Medien-/Urheberrecht zu Übersetzung der tagesschau, Impressum, KI-Kennzeichnung (EU AI Act Art. 50) – vor der Monetarisierung
- [x] **Du:** Entscheidung E1 treffen (30.11.: bei der Übersetzung bleiben)
- [ ] ~~**Agent:** Bei „Newsroom zuerst":~~ entfällt nach E1 – Videoskript aus der geprüften Newsroom-Artikelrevision statt aus der Übersetzung erzeugen (Arbeitspaket N7 in `docs/plans/almanya24-news-platform/work-packages.md`); tagesschau bleibt Themen- und Faktensignal

### M3 – Avatar-Pilot

- [x] **Du:** HeyGen-Zugang (Pro-Plan, Web) – Clips werden über die Weboberfläche bestellt (`anchor.submit_via: web`, `btcedu heygen-web-login|check|clip`); Look 1 = Studio-Avatar „Shirley“ (Front, transparente WebM-Vorlage), Avatar III
- [x] **Agent:** Bereitschaftsprüfung und Rechte-Datei unterscheiden Stock-, Photo-Avatar und digitalen Zwilling (Growth-Plan Punkt 5); Profil `avatar_type` passend setzen – *02.12.: Profil `avatar_type: studio_avatar` (Shirley = HeyGen-Stock); für Stock entfallen Einwilligung und Stimme/Abbild, Lizenz für synthetisches Video, Geltungsbereich, Freigabe und KI-Hinweistext bleiben Pflicht*
Bildaufbau (Plan vom 01.12.): Moderatorin im Studio neben einer Bildwand mit Themenbild und
Schlagwort, Zoom in die Wand → Vollbild-Material mit Sprecherstimme, zurück ins Studio. Das Studio
steckt als Hintergrund in der HeyGen-Vorlage (`opaque_mp4`, keine Freistellung); der Pi setzt das
Themenbild in die Wand. Eine Vorlage pro Look, die Kameras (total/halbnah/nah, langsame Fahrt)
schneidet der Pi aus diesem einen Bild – ein anderer Avatar ist damit nur eine neue Vorlagen-ID.
Entscheidungen 01.12.: Annie bleibt vorerst (später leicht tauschbar), Stimme vorerst egal,
mehrere Kameras (lebendiger).

- [x] **Agent:** Studio-Hintergrund im ALMANYA24-Design entwerfen (Platte + Bildwand, Marken-
  farben, selbst gerendert) → **Du:** freigeben – *01.12.: Wunsch „wie tagesschau“ umgesetzt
  (durchgehende LED-Wand, Themenbild rahmenlos mit Schlagzeile, Nah-Kamera ohne Wandbild);
  02.12.: LED-Wand-Studio mit Eröffnungsfahrt freigegeben („perfekt“)*
- [x] **Agent:** Wandgrafik pro Szene erzeugen (Themenbild + Schlagzeile als ein Bild) –
  *entfällt (02.12.): die tagesschau zeigt im Moderationsbild nur das Themenbild ohne Text,
  Schlagzeilen nur auf eigenen Vollbildgrafiken; unser Studio macht es ebenso*
- [x] **Agent:** Compositor im `opaque_mp4`-Modus: HeyGen-Clip unten, Bildwand darüber
- [x] **Agent:** Kameras als Ausschnitt je Szenenvorlage (total/halbnah/nah) mit langsamer Fahrt
  (Manifest-Feld `cameras`: `crop` + `push`)
- [x] **Agent:** Studio aus einem generierten Studiofoto bauen (`src/build_studio.py`):
  Platte, Wandebene, freigestellte Gesamtansicht, `manifest.candidate.json` (bereit laut
  Prüfung); wird erst mit dem Pilot zu `manifest.json`, sonst ändern sich die
  Render-Fingerabdrücke freigegebener Folgen
- [x] **Agent:** Eröffnung als Kamerafahrt durchs Studio auf die Moderatorin (Manifest-Feld
  `moves`: Tiefenwirkung, Schärfeverlagerung, eigener Bildpfad im Compositor)
- [x] **Agent:** Sprechpause (~2,5 s) vor dem ersten Satz der Eröffnung: Stille vor dem
  HeyGen-Ton und vor dem Kapitelton, Szenendauer und Zeitleiste mitführen
- [x] **Agent:** Front- und Seitenkamera auf zwei HeyGen-Vorlagen abbilden (Shirley Front
  `85355ebb…`, Seite `bb920e41…`) – Look-Feld `side_look_id`, Profil
  `side_templates: [studio_anchor_return]`, eigener Auftrag je Kamera, Studio-Kamera
  `studio_anchor_return` näher gefasst
- [x] **Agent:** ein HeyGen-Auftrag pro Sendung (Moderationsteile zu einer Tonspur, danach
  schneiden) statt 14 Einzelaufträge (≈ 1 h → ≈ 8 min) – Profil `anchor.batch_orders`,
  Grenze `batch_max_seconds: 300`; Szenen spielen ihr Zeitfenster im gemeinsamen Clip
- [x] **Agent:** Übergang Studio → Vollbild als Zoom in die Bildwand, Intro-/Outro-Sting,
  KI-Hinweis im Bild – *02.12.: harter Schnitt wie bei der tagesschau (kein Zoom), Intro/Outro
  bestehen; KI-Hinweis oben links in jeder Moderationsszene aus `ai_disclosure_text` der
  Rechte-Datei, Render verweigert ohne Text (fail-closed)*
- [x] **Agent:** `anchor-readiness --online` auf HeyGen v3 umstellen – *02.12.: v3-Endpunkte; bei Web-Bestellung werden die Vorlagenvideos (Front, Seite) geprüft statt Looks; echter Lauf: Schlüssel gültig, beide Vorlagen fertig*
- [x] **Du:** Rechte-Datei außerhalb des Repos anlegen, KI-Hinweistext freigeben – *05.12.:
  im Auftrag des Betreibers angelegt (`~/.config/btcedu/anchor-rights.json`, nur für den
  Pipeline-Nutzer lesbar): Stock-Avatar Shirley, Lizenz zur synthetischen Videoerzeugung über
  das HeyGen-Abo, Kanal almanya24-youtube, weltweit, gültig bis 05.12.2027, KI-Hinweis
  „Sunucu yapay zekâ ile oluşturulmuştur.“; Widerruf jederzeit mit `"revoked": true`*
- [x] **Agent:** Pilot vorbereiten – *02.12.: Platzhalter-Looks entfernt (nur Shirley);
  Folgen mit Moderatorin im Bild werden nie automatisch veröffentlicht, sondern warten auf
  die Publish-Freigabe (normale Sendung weiter automatisch); Bereitschaft: 34 pass, 2 blockiert
  (Rechte-Datei, Studio-Manifest)*
- [x] **Agent:** Pilot freischalten – *05.12.: Profil zeigt auf die Rechte-Datei, Studio-Manifest
  aktiv (ohne `ANCHOR_ENABLED` rendert die Sendung weiter nach Kapiteln), Bereitschaft
  50 pass / 0 blockiert / 2 gewollte Warnungen (Avatar noch aus; Ziel production `unlisted`).
  Pilot steuert `~/.config/btcedu/enable-anchor.sh` (Cron 06:00, Protokoll daneben): an, sobald
  05.12. veröffentlicht ist; aus nach 3 veröffentlichten Avatar-Folgen, spätestens am 12.12.
  (auch wenn HeyGen jeden Abend scheitert); beides unter der Pipeline-Sperre
  `data/pipeline.lock` mit Neustart von btcedu-web; gibt am 08.12. auf, falls 05.12. bis
  dahin nicht online ist. Folge: alle unveröffentlichten Renders (u. a. 01.–03.12.) gelten
  als veraltet (Studio im Fingerabdruck) und bräuchten `render --force` + Gate 3 – verwerfen*
- [ ] **Agent:** 3 Folgen mit Avatar `unlisted` (ab 06.12.), Vergleich der Zuschauerbindung
  mit/ohne Avatar – *07.12.: 2 von 3 veröffentlicht (05.12., 06.12.); Betreiber bestätigt,
  dass das HeyGen-Abo die kommerzielle Nutzung auf YouTube erlaubt*
- [x] **Du:** Nach dem Pilot entscheiden: Avatar dauerhaft? – *07.12.: ja, Avatar bleibt an;
  Cron-Zeile von `enable-anchor.sh` entfernt, `ANCHOR_ENABLED=true` bleibt*
- [ ] **Agent:** Betreiber-Kritik 07.12. an der Folge 06.12.
  - [x] Aufzählungspunkte („BUGÜN“) zu früh – *`6731810`: Einblendungen ignorierten den
    2,5-s-Vorlauf der Studio-Kamerafahrt; jetzt synchron, Szenen-Cache berücksichtigt
    Einblendezeiten (QA freigegeben)*
  - [x] Stimme – *06.12. sprach noch Nazlı Yeni; İrem mit Studioklang gilt seit `5cf6688`,
    erste Folge 07.12. Nach dieser Folge zurück auf Nazlı Yeni (`0a3ffc9`, Betreiber 08.12.:
    „die vorherige Stimme gefällt besser“; in beiden ElevenLabs-Konten vorhanden)*
  - [x] Intro billig, Musik zu kurz – *3D-Intro (Kamerafahrt über die Deutschlandkarte,
    dann Logo, Datum per Folge) als Clip gerendert; 6 Titelmusik-Varianten (Eleven Music,
    Creator-Tarif: kommerziell ohne Namensnennung) mit Nachlauf unter der Begrüßung als
    Vorschau in `data/assets/tagesschau_tr/intro3d/preview/`. Betreiber wählt `v2_A_orchestral`
    (07.12., zuerst A_orchestral) und wünscht Politiker und ikonische Momente im Rhythmus, auch
    als Video, mit Würfel-Übergängen. Erste Fassung wechselte ab ~4 s zu schnell (Schnitte auf
    Einzelakzenten statt auf dem Takt). Jetzt `preview_takt.mp4`: die Musik hat alle 2 s eine
    Takt-Eins (1,46/3,46/…/13,46 s, gemessen); 8×5 Würfel kippen genau dort von Mauerfall 1989
    → Brandt → Kohl → Merkel → Scholz → Merz in die 3D-Karte, Logo auf 13,46 s, Intro ≈ 16 s.
    Drittes Bild am 08.12. auf Betreiberwunsch ersetzt: statt Kohl-Porträt mit Rand jetzt Kohl
    und Reagan am Brandenburger Tor (12.06.1987, gemeinfrei, White House Photographic Office);
    vorige Fassung in `intro3d/replaced/kohl1996/`. Vorschau der ersten Minute einer echten
    Folge: `intro3d/preview/erste_minute_07-12.mp4`.
    Nur gemeinfrei/CC0/CC BY (kein CC BY-SA, sonst müsste das Intro samt Musik unter BY-SA
    stehen); Quellen und Urheber in `intro3d/montage/credits.json` → in die
    Videobeschreibung.* ~~Variante wählen~~; Betreiber gibt am 08.12. frei, eingebaut in
    `fb81c17`: Profil `render.intro_video` (stumme Sequenz `intro3d/intro_sequence.mp4`,
    15,96 s) mit Datum je Folge, Titelmusik nach dem Zusammenfügen gemischt (voll im Intro,
    unter den ersten Worten ≈ −15 dB, dann ausgeblendet; −15 LUFS wie die Stings),
    Nachweise mit Lizenz-Link und Bearbeitungsvermerk aus `intro_sequence.credits.json` in
    Manifest und Beschreibung. Fehlen Clip, Musik oder vollständige Nachweise → alte Karte.
    Erste Folge mit Sequenz: 09.12. – danach ansehen.
  - [ ] Avatar wirkt unecht – *`7ac628c` stellte die Moderatorin hinter das Pult; am 08.12.
    zurückgenommen (`fa836ad`, Betreiber: „hinter dem Pult wirkt sie seltsam, vorher war es
    schöner“), sie steht wieder davor.* **Agent:** Vergleichsclip HeyGen Avatar IV vs. III mit gleicher Stimme
    (wenige Credits), danach Empfehlung; langfristig eigenes Markengesicht (Option B)
- [ ] **Agent:** anchorgen nach vorübergehendem HeyGen-Fehler automatisch wiederholen – am
  08.12. scheiterte die Bestellung zweimal an `open template failed before ordering
  (TimeoutError)` (keine Credits verbraucht); die Folge blieb FAILED, bis `btcedu retry` sie
  23:10 durchbrachte, online erst 23:42. Begrenzter Neuversuch nur für Fehler vor der Bestellung
- [ ] **Agent:** Wetter in Avatar-Folgen verbessern – heute liest die Moderatorin das Wetter
  ≈ 65 s lang im Studio (`studio_weather_handover`); prüfen, ob die bestehende Wetterkarte
  (Vollbild nach kurzer Übergabe wie bei der tagesschau, oder auf der LED-Wand neben ihr)
  besser aussieht – Vergleichsrender an einer echten Folge, dann Entscheidung

### M4 – Pünktlichkeit und Kosten

- [x] **Agent:** TTS-Kapitel parallel synthetisieren (Ziel < 10 min statt 28 min, innerhalb der ElevenLabs-Gleichzeitigkeitsgrenze) – *04.12.: erreicht, 201 s*
  - [x] Parallelisierung umgesetzt (`1150e69`, Hochrechnung 26 → ≈ 16–17 min) – Ziel noch nicht erreicht, Engpass ist die Stotterprüfung
  - [x] **Agent:** ersten Produktionslauf messen – *04.12.: 02.12. 1209 s, 03.12. 1199 s (vorher 26–28 min), 21 Takes, `parallel_takes=4`, nur 53 s Warten auf ElevenLabs – der Rest ist CPU (Stotterprüfung)*
  - [x] **Du:** Stotterprüfung darf billiger werden (30.11.: nur Satzanfänge prüfen)
  - [x] **Agent:** Stotterprüfung auf die Satzanfänge beschränken – *04.12.: gemessen und verworfen. Whisper `small` kostet auf dem Pi ≈ 40 s pro Aufruf vor dem ersten Wort; 5 Satzanfänge einzeln 190 s statt 89 s für den ganzen Take, kurze Clips halluzinieren, zusammengeschnittene Anfänge bricht Whisper nach dem ersten Satz ab. Schnellere Dekodierung (−20 %) verlor Treffer (28 statt 32 von 50 eingebauten Stotterern). Umgesetzt stattdessen: Fehlalarme beseitigt (Apostroph-Endungen „Komisyonu'nun“, zusammengezogene Wörter „yer yer“) – 12 von 17 nachprüfbaren Ablehnungen seit 24.11. wären entfallen, jede ein bezahlter Take plus ≈ 90 s Prüfung*
  - [x] **Agent:** Stotterprüfung auf den GitHub-Runner ausgelagert (`ab248b1`) – *04.12.: ein Runner pro TTS-Schritt, 28 Prüfungen dort (96 s), 0 auf dem Pi; TTS 201 s statt ≈ 20 min; Rückfall auf den Pi bei jedem Fehler*
- [ ] **Agent:** Avatar-Erzeugung parallel zur übrigen Renderer-Vorbereitung (wartet auf E2, Avatar ist aus)
- [ ] ~~**Agent:** Textmodelle des Produktionspfads auf direkte API mit Kostenerfassung (E3)~~ entfällt nach E3 (Copilot CLI bleibt)
- [ ] **Agent:** Hörprobe ElevenLabs-Modelle; Transkriptionsvergleich per `regression-run` (braucht Budget)
- [ ] Ziel erreicht: 7 Tage in Folge vor 21:30 Uhr online
- [x] **Agent:** Aufnahme absichern (`~/projects/ard-recorder`) – seit 05.12. verworfen, Folge
  kam dann erst über den YouTube-Upload: 05.12. Endschnitt an einer Pause **vor** dem Wetter
  (Rohdatei vollständig), 06.12. Live-Stream nach 280 s abgebrochen, Neustart 20:05 ohne die
  ersten 5 min – *07.12.: `8315a9b` läuft das Wetter über den Schnitt hinaus, wird hinter dem
  Wetter nachgeschnitten (Nachlauf 05.12.: Ende 1054 s statt 973 s, vollständig bestätigt;
  28.11.–04.12. unverändert); `2e3cebf` ein Live-Start > 30 s nach Sendebeginn wird
  abgelehnt, die Mediathek liefert die vollständige Sendung (am 06.12. ab 20:43 verfügbar)*
  - [ ] **Agent:** Mediathek-Weg an einem echten Abbruch belegen (bisher stammt jede Aufnahme
    von `ard_live`; ob der Schnitt dort die Eröffnungsansage findet, ist noch offen)
- [x] **Agent:** HeyGen-Guthaben überwachen – *07.12.: `1127ac1` `btcedu heygen-web-check`
  speichert den Stand (Crontab täglich 12:30), WhatsApp-Warnung unter 150 Credits höchstens
  einmal am Tag, Zeile im Guthaben-Dialog des Dashboards und in `btcedu credits`; erster
  Stand 933 Credits (≈ 20–30 je Avatar-Folge)*

### M5 – Wachstum

- [ ] **Agent:** `thumbnail_generator` in die Pipeline (Gesicht/Foto + 2–4 große türkische Wörter, Varianten)
- [ ] **Agent:** Titel nach Neugier-Muster, Playlisten nach Thema, angehefteter Kommentar mit Website-Link
- [ ] **Agent:** Shorts 9:16 je Meldung aus vorhandenen Bausteinen (keine zweite Render-Logik)
- [ ] **Agent:** YouTube-Statistik (Aufrufe, Klickrate, Zuschauerkurve) ins Dashboard
- [x] **Du:** YouTube-Kanal bestätigen (Telefonnummer in YouTube Studio) – *07.12.: erledigt*; Voraussetzung, dass
  YouTube die Videokapitel und eigene Vorschaubilder anzeigt. Die Kapitelmarken stehen schon in
  jeder Beschreibung (Zeitleiste aus dem Render, erste 0:00, je ≥ 10 s)
- [ ] **Agent:** Nach der Bestätigung Kapitel an einer Folge prüfen; ältere Uploads nicht ändern
- [ ] **Du:** Instagram-Business-Konto und Meta-App, falls Reels gewünscht

### M6 – Website live

- [x] **Du:** Domain festlegen (E4) – almanya24.de
- [ ] **Agent:** Newsroom vom Vorschau- in den Produktionsbetrieb (eigene DB, `btcedu site build/publish/switch`), noindex entfernen
- [ ] **Agent + Du:** Impressum (verantwortliche Person für journalistische Inhalte), Datenschutz, Korrekturhinweise
- [ ] **Agent:** Sitemap, strukturierte Daten `NewsArticle`, Verlinkung Video ↔ Artikel
- [ ] **Du:** Google Search Console, später Google News und AdSense
- [x] **Agent:** E-Mail `info@almanya24.de` anlegen – *07.12.: Alias auf dem einzigen Postfach
  des Domainpakets (`webmaster@`, 2 GB; weitere Postfächer kosten extra); Strato nimmt die
  Adresse an (SMTP-Empfängerprüfung 250, unbekannte Adresse 550)*
  - [x] **Du:** Entscheiden, ob Impressum/Kontakt auf `info@` umgestellt werden – *07.12.: ja.
    Strato-Filter „info@almanya24.de weiterleiten“ (aktiv): Umleitung an die bisherige
    Gmail-Adresse, Kopie bleibt im Postfach. Umgestellt: `NEWSROOM_SITE_CONTACT`,
    `NEWSROOM_FETCH_CONTACT` (.env, Sicherung daneben), statische Seiten in
    `data/public/almanya24` (Start, Impressum, Datenschutz, Nutzungsbedingungen)*
    - [x] **Du:** `sudo bash data/public/install-public-pages.sh` – *07.12.: eingespielt;
      Impressum, Datenschutz, Nutzungsbedingungen zeigen nur noch `info@almanya24.de`*
    - [ ] **Du:** Testmail an `info@almanya24.de` schicken (muss in Gmail ankommen)
    - [ ] **Agent:** Künye der Nachrichtenseite nach dem Tageslauf 07.12. 21:16 prüfen
- [x] **Agent + Du:** Admin-Panel unter `admin.almanya24.de` = heutiges Dashboard
  (sahimi.app/dashboard). Empfehlung statt `almanya24.de/admin`: eigener Ursprung (Cookies und
  Sitzung getrennt von der öffentlichen Seite), nicht über die Website auffindbar, später
  leicht abzuschotten. Du: Subdomain bei Strato + DynDNS; Agent: Caddy-Block und Dashboard
  dorthin; Du: Caddy neu laden (sudo); sahimi.app/dashboard leitet danach um – *07.12.:
  Subdomain angelegt, CNAME auf `almanya24.de` (folgt dessen DynDNS, löst öffentlich auf);
  Caddy-Block per `data/public/install-almanya24-admin.sh` eingespielt (`/` → `/dashboard/`,
  gleiche Anmeldung, Let's-Encrypt-Zertifikat bis 07.03.2027, unbekannte Pfade 404);
  sahimi.app/dashboard bleibt parallel erreichbar (keine Umleitung nötig, nichts verlinkt
  fest darauf)*

### M7 – Monetarisierung

- [ ] **Du:** Partnerprogramm beantragen, sobald die Schwellen erreicht sind
- [ ] **Agent + Du:** Mediadaten für Sponsoren (Reichweite, Zielgruppe), erste Sponsoranfragen
- [ ] **Agent:** Monatlicher Abgleich Einnahmen gegen Kosten im Statuslog

## Arbeitsweise mit Agenten

### Team

| Rolle | Agent (`.github/agents/`) | Ersetzt im Unternehmen |
|---|---|---|
| Koordination | `roadmap-lead` | Projektleitung |
| Pipeline, Laufzeit, Kosten | `pipeline-engineer` | Backend-Entwickler |
| Veröffentlichung und Wachstum | `youtube-growth` | YouTube-/Growth-Manager |
| Avatar und Studio | `avatar-studio` | Motion-/Video-Techniker |
| Newsroom und Website | `newsroom-web` | Web-Entwickler, SEO |
| Prüfung | `qa-reviewer` | Code-Review, QA |

**Nicht durch Agenten ersetzbar:** du als Betreiber (Konten, Verträge, Geld,
Entscheidungen E1–E5), eine Person mit redaktioneller Verantwortung
(Impressum, Korrekturen), einmalig eine Medienrechtsberatung. Optional extern:
Designer für Logo und Studio, später Vertrieb für Sponsoren.

### Autopilot

Ein Lauf erledigt **einen** Fahrplanpunkt im Worktree
`../bitcoin-education-roadmap` (Branch `roadmap`). Er ruft keine
kostenpflichtigen Dienste auf. Seit 2026-11-12 darf er den geprüften Stand auch
selbst übernehmen, pushen und ausrollen; `run.sh` verweigert den Start zwischen
19:30 und 23:30 Uhr von sich aus. Start in `tmux`, damit der Lauf eine
getrennte SSH-Verbindung übersteht:

```bash
tmux new -s roadmap
cd ~/AI-Startup-Lab/bitcoin-education
copilot --agent roadmap-lead --autopilot --max-autopilot-continues 15 \
  --deny-tool 'shell(sudo)' \
  -p "Arbeite den nächsten Agent-Punkt aus docs/ROADMAP.md ab."
```

Bequemer: im Dashboard unter **Fahrplan** im Feld „Koordinator" schreiben
(Haken „Autopilot" für selbstständiges Arbeiten). Das startet denselben Aufruf
in der tmux-Sitzung `roadmap-lead`; alle Nachrichten gehören zu einem Gespräch.

Soll ein Lauf nichts übernehmen, die Sperren wieder mitgeben:
`--deny-tool 'shell(git push)' --deny-tool 'shell(./run.sh)'`. Übernehmen von
Hand geht weiterhin: `git merge --ff-only roadmap`, dann `git push` und
`./run.sh` (nicht zwischen 19:30 und 23:30 Uhr).

### Prompts

- Normalfall: *„Arbeite den nächsten Agent-Punkt aus docs/ROADMAP.md ab."*
- Gezielt: *„Erledige in docs/ROADMAP.md den Punkt ‚TTS-Kapitel parallel
  synthetisieren' (M4). Messe die Laufzeit vorher und nachher mit
  `btcedu regression-run`."*
- Mit Budget: *„… Du darfst dafür bis zu 5 USD bei ElevenLabs ausgeben."*
- Nur Stand: *„Wo stehen wir? Fasse docs/ROADMAP.md zusammen und nenne meine
  offenen Aufgaben."*

## Offene Entscheidungen

| Nr. | Frage | Empfehlung |
|---|---|---|
| E1 | Bleibt die Sendung eine Übersetzung der tagesschau oder wird sie aus eigenen, belegten Newsroom-Texten erzeugt? | **Entschieden 30.11.: bei der Übersetzung bleiben** (Risiko bewusst getragen; Rechtsberatung vor Monetarisierung bleibt empfohlen) |
| E2 | Avatar-Option A, B oder C? | **Entschieden 30.11.: A als Pilot, B als Ziel** |
| E3 | Textmodelle im Produktionspfad: Copilot CLI oder direkte API? | **Entschieden 30.11.: Copilot CLI bleibt** |
| E4 | Domain und Markenname der Website | **Entschieden 30.11.: almanya24.de** (bei Strato; .org/.info/.online ebenfalls registriert) |
| E5 | Ab wann `public` statt `unlisted`? | nach 7 fehlerfreien Tagen; umschalten mit dem Dashboard-Schalter „YouTube" |

## Nächste Schritte

1. **Du:** Testmail an `info@almanya24.de` schicken (muss in Gmail ankommen, notfalls im Spam).
2. **Du:** Die Folge 05.12. steht zweimal auf dem Kanal (`UcsyGysRYbs`, `f5WcYBL6rko`,
   beide nicht gelistet) – eine davon löschen?
3. **Agent:** Pünktlichkeit – 09.12. und 10.12. erst gegen 22:15 online (Ziel M4: vor 21:30);
   Engpass je Stufe aus den PipelineRun-Zeiten bestimmen und den größten Block angehen.
4. **Agent:** anchorgen nach vorübergehendem HeyGen-Fehler automatisch wiederholen (M3).
5. **Du:** Wetter in Avatar-Folgen – Variante wählen (Befund 11.12.: die Moderatorin ist beim
   Wetter nie zu sehen, die Wetterkarte läuft im Vollbild, HeyGen erzeugt trotzdem täglich
   einen ~68-s-Clip, ≈ 4,5 Credits, der verworfen wird). **A (empfohlen):** kurze Übergabe im
   Studio (nur der Übergabesatz, ~4 s HeyGen), dann Vollbild-Wetterkarte wie tagesschau –
   spart ~4 Credits je Folge. **B:** Moderatorin die ganze Wetterstrecke im Studio vor der
   Karte an der Wand – nutzt den Clip, aber das Compositing mit Video an der Wand braucht auf
   dem Pi > 4 GB (earlyoom beendete am 11.12. Home Assistant; nur bei lokalem Render-Rückfall
   relevant). Danach **Agent:** Umsetzung tagsüber mit Tests/QA.
   **Du:** Avatar IV/V – mit Shirley nicht möglich („Dieser Avatar unterstützt die Engines
   Avatar IV oder V nicht“); nur mit anderem Stock-Avatar oder eigenem Digital Twin.
6. **Agent:** Kleinkram – Studio-Upload: Grund im Indeterminate-Fehlertext und Log je
   Runde; vorbestehend rote Tests `tests/test_video_enhancements.py`
   (`test_all_enhancements_together`, `test_the_news_profile_shows_still_pictures`).
7. **Du:** Die früher im Chat sichtbaren API-Schlüssel erneuern.
8. **Du:** E5 – nach 7 fehlerfreien Tagen (bisher 09.12. und 10.12.) den Dashboard-Schalter
   „YouTube" auf „Öffentlich".
9. **Agent:** Tests für den Intro-Wand-Neubau (`core/intro_wall.py`, `scripts/build_intro_wall.py`
   inkl. `--side`) und für Eröffnungs-`pull`/Überblendung (seit 17.12. ungenutzt: entfernen oder absichern).

## Einordnung älterer Pläne

| Datei | Status |
|---|---|
| `docs/plans/almanya24-growth-plan.md` (2026-10-12) | Grundlage für M3–M5; Phase 1 (Grafiken, Bewegung, Rundown, Karten) weitgehend umgesetzt |
| `docs/plans/almanya24-news-platform/` | Detailarchitektur und Arbeitspakete des Newsrooms, gilt für M2/M6 |
| `docs/plans/almanya24-media-roadmap.md`, `ai-news-anchor.md`, `almanya24-avatar-iii-recovery.md` | Avatar-Historie, umgesetzt bis auf externe Blocker |
| `PLAN.md`, `IMPROVEMENTS.md`, `TAGESSCHAU_IMPROVEMENTS.md`, `docs/plans/status-report-and-next-steps.md` | veraltet (Stand Juli/August 2026), nur Historie |

## Statuslog

| Datum | Eintrag |
|---|---|
| 2026-12-22 | Intro-Kamera 2 nach Betreibervorgabe (Kamera links, Pult rechts, grüne Wand). Ergebnis, wie geliefert: Die Titelblende geht in eine Nahaufnahme der Pultkante über (1,04 s, davon 0,44 s ohne Blende), harter Schnitt in die Totale von links (bestellt war eine Schärfeverlagerung ohne Schnitt); die Moderatorin kommt von rechts vor dem Pult ins Bild, die Kamera fährt mit, sie bleibt vor dem Pult stehen; Schnitt auf die HeyGen-Hauptkamera. Bekannte Grenze: am Schnitt schaut sie im Dreiviertelprofil in Kamera 2, nicht zu K1, beide Gesichter sind also zu sehen. Seedance 2.5 Referenzmodus 1080p, Hauptkonto, Referenzen = unser Studio mit grüner Wand und K1-Bild mit ihrer Endposition. Zwei Takes, 228 Credits: Take 1 verworfen (sie endete hinter dem Pult), Take 2 bis Quellbild 185 (0-basiert). Die Wand ist wieder Greenscreen: pro Folge setzt `core/intro_wall.py` das Bild des Tages ein (Messung `scripts/build_intro_wall.py --side`: Anker im letzten verwendeten Bild an den Fugen, Verfolgung auf den Fugen, 0 eingefrorene Bilder, Fugenversatz Median 7,0 px, 95 % 8,7 px; Leinwand mit Rand, damit am Plattenrand nichts Schwarzes erscheint); gespeicherte Ersatzsequenz mit der neutralen Studiografik. Intro 22,8 s. Isolierter lokaler Render 20.12. (`render_check7`, Wand neu gebaut mit dem Tagesbild): 580,34 s = Sendung − 0,24 s, ch01 ab 22,80 s, alle Kapitel und Stimme 0,24 s früher (Kreuzkorrelation 0,26 s), Schwarzbilder wie in der Sendung, keine Stille im Intro, −15,0 LUFS wie gesendet, KI-Hinweis erst ab dem ersten Sendungsbild, gleiches Wandbild vor und nach dem Schnitt. |
| 2026-12-17 | Sendungs-Intro wie bei einem Sender aufgelöst: Statt Seedance-Moderatorin und HeyGen-Moderatorin in identischer Einstellung (Gesicht fiel auf) folgt nach dem 3D-Titel eine zweite Kamera (Steadicam schräg von hinten) der Moderatorin zum Pult; geschnitten wird in ihrer Drehung auf die Hauptkamera (HeyGen). Seedance 2.5 Flash im Referenzmodus (51 Credits, altes Konto, 720p, auf 1080p skaliert, 24-fps-Take mit 25 fps abgespielt), Schnitt nach Quellbild 192 (8,0 s des Takes), Intro 23,04 s. Das Intro ist wieder eine feste Datei (kein Neubau pro Folge), die Wand zeigt im Opener die Skyline, das Bild des Tages ab der Hauptkamera; Rückzoom der Eröffnung entfernt (Studio 1.6.0), Überblendung nur noch bei einer Eröffnungskamera mit `pull`. Isolierter lokaler Render 16.12. (`render_check5`): 550,61 s = Sendung − 2,36 s, Timeline ch01 ab 23,04 s, Stimme bei 23,9 s, keine Schwarzbilder, kein KI-Hinweis im Seedance-Teil, Schnitt im Profil der Drehung auf die frontale Hauptkamera. |
| 2026-12-17 | Übergang Intro → Sendung ohne Handsprung: Der Seedance-Clip endet mit gefalteten Händen, HeyGen beginnt jeden Tag anders. Die Titelsequenz (gespeichert und neu gebaut) zoomt jetzt 1,2 s lang 25 % auf Kopf und Oberkörper und hält, während der Renderer 0,6 s in das erste Sendungsbild überblendet; die Eröffnung zoomt in 1,6 s auf die Halbtotale zurück (`cameras.studio_opening_wide.pull`, Studio 1.5.0). Neuer grüner Take (189 Credits, Moderatorin schaut beim Gehen zur Kamera statt im Profil zur Wand), neu gemessen. KI-Hinweis nicht mehr im Seedance-Teil (Betreibervorgabe), er blendet mit dem ersten Sendungsbild ein. Isolierter lokaler Render 16.12.: Länge wie die Sendung, keine Schwarzbilder, Stimme bei 26,25 s wie gesendet, Hände am Übergang nicht im Bild; Ersatzsequenz-Pfad: letztes Intro- vs. erstes Sendungsbild 1,93/255. |
| 2026-12-16 | Tagesbild im Sendungs-Intro schon während der Kamerafahrt: zweiter Seedance-Take derselben Fahrt mit grüner LED-Wand (altes Konto, 189 Credits). `scripts/build_intro_wall.py` misst einmalig Key, Shot ohne Grün und die Lage der Studioplatte je Frame (KLT auf den Panelfugen, Drift 17,9 px über den Weg verteilt, Ruhe ab Frame 220, Fugen-Residuum Median 2,5 px); `core/intro_wall.py` legt das Opening-Bild jeder Folge genau wie im Opening auf die Platte (Messung Schema 2, ersetzt den Wechsel im Ruhebild). Isolierter lokaler Render 16.12: Bild klebt während der ganzen Fahrt an den Panels, keine Schwarzframes, Wandänderung am Schnitt 1,95/255, ab ch01 pixelgleich mit der Sendung (Stimme und Mund synchron), Neubau rund 130 s. |
| 2026-12-16 | Wandbild im Sendungs-Intro wieder tagesaktuell: Sobald die Kamera der Seedance-Fahrt steht (ab 8,2 s), blendet die Studiowand in 0,6 s auf das Opening-Bild des Tages über; jede Folge baut die Sequenz dafür neu (`core/intro_wall.py`, Messung einmalig mit `scripts/build_intro_wall.py`, MODNet-Maske, Registrierung 0,31 px). Feste Opening-Wand entfernt (Studio 1.4.0). Voller Ersatz während der Fahrt verworfen (Artefakte an Pult, Boden und Fugen). Isolierter Render 15.12: Wechsel sauber, Schnitt SSIM 0,93. „Stimme kommt zuerst“ in der Vorschau lag am alten 2,5-s-Vorlauf-Clip; mit 0,8 s emuliert synchron. HeyGen-Credit 0,018 EUR (0,0194 USD), Raten 0,0013/0,0065 USD/s. |
| 2026-12-16 | Neues Sendungs-Intro: 3D-Titel, dann eine 10-s-Kamerafahrt (Seedance 2.5 über HeyGen, altes Konto, 189 Credits) ins Studio, die exakt auf der Opening-Halbtotale endet. Das Datum blendet vorher aus, ch01 schließt ohne Schwarzblende an (`intro_cut_to_opening`), das Wandbild im Opening ist fest (`opening_display_media`), die Opening-Bewegung fährt nicht mehr (`travel: false`), Vorlauf 0,8 s. Isolierter lokaler Render 15.12 über `render_video`: Intro 25,4 s, Sprecherin in jedem Frame am Übergang, SSIM Übergabe 0,93. Vorher behoben: ein leerer Studio-Frame bei mitten im Clip geschnittenen Shots (`9132525`, betraf auch die Produktion). |
| 2026-12-11 | Avatar-IV-Vergleich nicht möglich: HeyGen sperrt IV/V für den Stock-Avatar Shirley (kostenlos geprüft, nichts bestellt). Wetter: Moderatorin beim Wetter nie im Bild, der täglich bezahlte ~68-s-Wetterclip wird verworfen; Studio-Wetterszene mit Video an der Wand braucht auf dem Pi > 4 GB (Scratch-Test, earlyoom beendete Home Assistant, startete neu; zweiter Versuch mit Speicherwächter ohne Folgen abgebrochen) |
| 2026-12-11 | Geprüft: 09.12. und 10.12. kamen über die lokale Aufnahme, liefen ohne Eingriff durch und sind nicht gelistet online (`O2ztltKXAMs`, `LT5U1wvdCkc`), beide mit 3D-Intro, 6 Bildnachweisen und ohne Raumton (Pausen −70/−73 dBFS); HeyGen-Guthaben-Log läuft (852 Credits); online jeweils erst ~22:15 |
| 2026-12-09 | Folge 08.12. auf Betreiberwunsch neu erzeugt (GitHub-Render, keine neuen TTS-/HeyGen-Kosten): 3D-Intro mit Datum, ohne Raumton (Pausen −76,8 statt −59,9 dBFS), 8:04. Unter Pipeline-Sperre PUBLISHED→APPROVED und `publish --force`: neu `DqXrR5Fb418` (nicht gelistet, ohne Handarbeit veröffentlicht, Intro-Nachweise und verschobene Kapitelmarken in der Beschreibung); alte Fassung `oi6SvnzPKrM` gelöscht. Hinweis: für erzwungenes Neu-Veröffentlichen gibt es keinen CLI-Weg, der den Status zurücksetzt |
| 2026-12-09 | Betreiber: bei 1080p bleiben (`05df025`, Schalter `render.output_resolution` bleibt im Code, in keinem Profil gesetzt); die 7 Testvideos auf dem Kanal gelöscht |
| 2026-12-09 | Test-Uploads: 9e6a629 reichte nicht – Studio zeigt beim Speichern während der YouTube-Vorabprüfung eine Warnung, deren Wegklicken einen privaten Entwurf hinterließ (eigentliche Ursache 03./07./08.12.). Fix `d228482`: „OK“, warten, erneut speichern bis „Video ist veröffentlicht“; per echtem Upload belegt. 1440p-Vergleich: 1080p-Wiedergabe kaum besser, nur zusätzliche 1440p-Stufe |
| 2026-12-09 | Upload in 1440p (`b9ae04c`, QA freigegeben): Kapitel bleiben 1080p, nur das fertige Programm wird nach Musik-Mix und 1080p-Untertitelkopie mit Lanczos auf 2560×1440 skaliert; Scratch-Render geprüft (6,3 Mbit/s, Ton durchgehend). Erste Folge: 09.12. |
| 2026-12-09 | Betreiber: Rauschen beim Sprecher (08.12.) und Bild zu pixelig. Rauschen = künstlicher Raumton der voice_room-Kette (Pausen −77 → −60 dBFS), im Profil abgeschaltet (`0292eae`). Nebenbefund: 03., 07. und 08.12. lagen im Studio als private Entwürfe ohne Sichtbarkeit, obwohl als veröffentlicht verbucht; Entwürfe als „nicht gelistet“ abgeschlossen, Uploader prüft die Auswahl jetzt (`9e6a629`). Bild: YouTube-Bitrate ist der Engpass, 1440p-Upload zur Entscheidung |
| 2026-12-09 | 3D-Intro freigegeben und eingebaut (`fb81c17`, QA freigegeben): Würfelmontage + Logo mit Datum je Folge, Titelmusik läuft unter der Eröffnung weiter, Bildnachweise in der Beschreibung; Scratch-Render geprüft (Ton durchgehend, Intro −15,2 / Kapitel −15,5 LUFS). Minuten-Vorschau korrigiert (zweite Hälfte war stumm: Mix endete mit der 30-s-Musik) |
| 2026-12-08 | Folge 08.12. scheiterte bei anchorgen zweimal an einem HeyGen-Zeitlimit vor der Bestellung; manueller `btcedu retry` 23:10: 9 Clips (0,59 USD), Avatar- und Videoprüfung automatisch ohne Befund, Render auf GitHub, 23:42 über YouTube Studio hochgeladen (nicht gelistet). Drittes Intro-Bild durch Kohl/Reagan am Brandenburger Tor 1987 (gemeinfrei) ersetzt, Vorschauen neu |
| 2026-12-08 | Betreiber nach der Folge 07.12.: Moderatorin wieder vor dem Pult (`fa836ad`, Revert von `7ac628c`) und wieder Nazlı Yeni statt İrem (`0a3ffc9`, Revert von `5cf6688`); gilt ab der Folge 08.12. Intro-Montage auf den Takt der Musik gelegt (Vorschau `preview_takt.mp4`, Einbau nach Freigabe) |
| 2026-12-07 | Betreiber-Kritik an 06.12. bearbeitet: Aufzählung synchron (`6731810`, Ursache Studio-Vorlauf), Pult-Korrektur (`7ac628c`), İrem-Stimme ab 07.12. (`5cf6688`); 3D-Intro-Clip und 6 Titelmusik-Varianten (Eleven Music, ≈ 0,5 USD) als Vorschau, Einbau nach Betreiberwahl |
| 2026-12-07 | Kontakt auf `info@almanya24.de` umgestellt (Betreiber-Entscheidung): Strato-Filter leitet an die bisherige Gmail-Adresse weiter (Kopie bleibt im Postfach); `.env`-Kontakte und statische Rechtstexte angepasst; Einspielen nach `/var/www` braucht sudo, die Künye der Nachrichtenseite folgt mit dem nächsten Tageslauf |
| 2026-12-07 | YouTube-Kanal bestätigt (Betreiber). Strato (Agent): Subdomain `admin.almanya24.de` als CNAME auf `almanya24.de` (öffentlich aufgelöst), `info@almanya24.de` als Alias auf dem einzigen Postfach (Empfang geprüft); Admin-Panel https://admin.almanya24.de/ live (Caddy-Block vom Betreiber per sudo eingespielt, Zertifikat und Anmeldung geprüft) |
| 2026-12-07 | Avatar bleibt dauerhaft an (Betreiber), Pilot-Abschaltung aus der Crontab entfernt. Rekorder abgesichert: Nachschnitt hinter das Wetter, wenn es über den Schnitt läuft (`8315a9b`; Nachlauf 05.12. vollständig bestätigt, 28.11.–04.12. unverändert), später Live-Start geht an die Mediathek (`2e3cebf`); gilt ab der Aufnahme 07.12. HeyGen-Guthaben wird täglich gelesen, Warnung unter 150 Credits, Anzeige im Dashboard (`1127ac1`, Stand 933) |
| 2026-12-07 | Stand geprüft: Avatar-Folgen 05.12. und 06.12. veröffentlicht (2 von 3 Pilotfolgen), 03.12. nachträglich ohne Avatar; HeyGen 933 Credits. Lokale Aufnahme seit 05.12. vom Rekorder verworfen (`completion_verified: false`: Schnitt vor dem Wetter bzw. Stream-Abbruch), daher Verarbeitung erst über den YouTube-Upload. Kapitelmarken stehen in jeder Beschreibung, YouTube zeigt sie erst nach Kanalbestätigung. Neue Punkte des Betreibers aufgenommen: Kapitel, info@almanya24.de, Admin-Panel admin.almanya24.de, Wetter in Avatar-Folgen |
| 2026-12-07 | Folgen 06.12. (https://youtu.be/EXzZRCsdM8U, erste mit Überblendungen/Nahkamera) und 03.12. (https://youtu.be/kJ3pL_vV7rg, ohne Avatar wie ursprünglich) auf Betreiber-Entscheidung trotz Übersetzungs-Hold veröffentlicht. Ursache des Holds behoben (`9799399`): bestätigte Befunde des Schiedsmodells werden mit eigenem Budget `quality_gate.max_adjudication_repairs` (2) nachübersetzt statt am aufgebrauchten YELLOW-Budget zu scheitern, auch Transkript-Befunde; Befunde ohne `story_id` werden über ihre Segmente einer Meldung zugeordnet, damit sie repariert oder notfalls aus der Sendung genommen werden. |
| 2026-12-06 | Feinschliff Avatar-Folge (Zuschauer-Bewertung Punkte 3–7): Bildprüfung per Vision (`imagegen.vision_check`, Copilot-CLI/claude-sonnet-5.5, fail-open; ≈17–28 Copilot-Credits/Folge, da Anthropic/OpenAI ohne Guthaben); Überblendungen 0,4 s zwischen Moderation und Bild, Kapitelanfang blendet aus dem letzten Bild des Vorkapitels; lange Moderationen (≥16 s) schneiden an einer Sprechpause auf die Nahkamera `studio_anchor_close`; Laufband aus; eigenes Vorschaubild `news_frame` (Moderatorin + Schlagzeile, setzt erst nach Kanal-Bestätigung per Telefon). Am Abend HeyGen-Bestellung 06.12. zweimal im Timeout („check template“) – Ursache Pi-Überlast durch neustartenden `immich-server` (Immich-DB-Laufwerk `/dev/sdb1` seit 20.10. weg), Container gestoppt, Bestellung danach ok. |
| 2026-12-06 | Erste Avatar-Folge veröffentlicht: 05.12. (`8967kjWAr2A`) → https://youtu.be/f5WcYBL6rko (nicht gelistet). Zwei Fehler auf dem Weg behoben: Remote-Render übertrug `anchor_enabled` nicht (Runner verwarf den Studio-Plan, „Render input hash mismatch“); Gate 3 band die Render-Freigabe nicht an das neue Video, wenn eine alte Freigabe existierte (Publish scheiterte an `artifact_integrity`) |
| 2026-12-06 | Avatar-Folge nach Zuschauer-Feedback überarbeitet (`22c2ed3`): Seitenkamera neu gerahmt + Kopfabstand-Prüfung im Auto-Check, Aufzählungen links neben der Moderatorin, keine blaue Themenkarte mehr (Moderatorin leitet über), Studio-Raumklang für die Stimme (`voice_room`, längengenau). Vergleichsvideo 05.12. → https://youtu.be/UcsyGysRYbs (nicht gelistet). YouTube zeigt trotz korrekter Zeitmarken keine Kapitel; Kanal ist noch nicht bestätigt (Studio verlangt Identitätsbestätigung). |
| 2026-12-06 | Avatar-Freigabe automatisiert (Entscheidung Betreiber): `anchor_autocheck` prüft jede Moderatorinnen-Szene (Bildanteil 5–60 %, Textur, Bewegung, Ton, Cliplänge) und gibt bei bestandener Prüfung selbst frei; Befund → wartet auf Mensch. Avatar-Folgen laden ohne Upload-Freigabe hoch (Profil-Privatsphäre: nicht gelistet). Schalter im Profil: `auto_approve_after_checks`, `publish_unattended`. Folge 05.12.: 12/12 Szenen ohne Befund (Bildanteil ≈ 20 %, Bewegung 5–17, Ton −18 dB) |
| 2026-12-06 | Avatar-Pilot gestartet mit Folge 05.12. (`8967kjWAr2A`, auf Wunsch des Betreibers): `ANCHOR_ENABLED=true`, ab sceneplan neu: 17 Szenen, 12 mit Moderatorin, 2 HeyGen-Web-Bestellungen (Front + Seite), 252,8 s, 0,83 USD. Fehlalarm behoben: Download-Prüfung hielt HeyGens VP9-WebM (`yuv420p` + `alpha_mode=1`) für undurchsichtig und schob ihn in Quarantäne. Clip-Freigabe = Review 780. Pilot-Cronskript erkennt Folgen jetzt über Titel/Sendedatum statt `tagesschau_`-ID |
| 2026-12-06 | QA-„hold" wird automatisch entschieden: Stories mit bestätigtem Sinnfehler nach allen Reparaturen fliegen aus dem Sendeskript (Grund in `script_omissions.json`), ein Hold nur auf nicht gesendete Stories hält die Veröffentlichung nicht mehr an; der Schiedsrichter-Grund geht in die Nachübersetzung. Folge 05.12.: Hold betraf nur s09 (nicht gesendet) → entfällt. Alte Publish-Freigaben 733/738/751/765/770 verworfen |
| 2026-12-05 | Avatar-Pilot freigeschaltet (im Auftrag des Betreibers): Rechte-Datei außerhalb des Repos, Profil-Verweis (`~` wird aufgelöst), Studio-Manifest aktiv; `anchor-readiness --online` 50 pass, 0 blockiert, 2 gewollte Warnungen (HeyGen-Web angemeldet, 991 Credits). Ohne `ANCHOR_ENABLED` ignoriert der Renderer die Studioszenen, die Sendung 05.12. rendert wie bisher; unveröffentlichte Renders 01.–03.12. gelten durch das Studio als veraltet. Pilot per Cron-Skript: an nach Veröffentlichung 05.12., aus nach 3 veröffentlichten Avatar-Folgen oder spätestens 12.12., jeweils unter `data/pipeline.lock`. 1160 Tests grün, qa-reviewer freigegeben nach dritter Runde |
| 2026-12-05 | `deploy/setup-web.sh` läuft unbeaufsichtigt (ohne Terminal oder `UNATTENDED=1`): keine Eingaben, `sudo -n`, apt mit `DEBIAN_FRONTEND=noninteractive` und begrenzter dpkg-Sperre; ohne sudo ohne Passwort und im Sendefenster bricht es sofort ab. `pre-push`-Hook (`.githooks/pre-push`, von `run.sh` verlinkt): jeder Commit außerhalb `docs/` braucht `QA-Review: freigegeben`. Beleg: 53 Tests (Hook, Sandbox-Lauf, Deploy-Sperren), qa-reviewer freigegeben nach zweiter Runde. Bekannte Grenze: der Trailer ist eine Selbstauskunft, `--no-verify` ist technisch nicht gesperrt |
| 2026-12-04 | Stotterprüfung auf dem GitHub-Runner (`ab248b1`): erste Folge 04.12. – TTS 201 s statt ≈ 20 min, 28 Prüfungen auf dem Runner, 0 lokal, Release gelöscht, Runner-Lauf 3:18 min erfolgreich. Gesamtlauf 20:32–21:29 (Upload https://youtu.be/4BYjUrKlNok), 2,78 USD. QA: zwei gezielte Nachübersetzungen nach „hold", danach „approve" |
| 2026-12-04 | Stotterprüfung offline validiert (keine ElevenLabs-Aufrufe): 90 abgenommene Takes aus 5 Folgen und 50 Takes mit eingebautem Stottern aus 3 Folgen, gleiche Transkription wie in Produktion. Neue Regeln: 3 Fehlalarme weniger, keine neue Ablehnung; Treffer 33 statt 32 von 50. Satzanfänge-Prüfung und schnellere Dekodierung gemessen und verworfen (teurer bzw. weniger Treffer). YouTube-API-Antrag zurückgestellt, Upload läuft über die Studio-Skripte |
| 2026-12-04 | Erste Folgen mit den neuen QA-Regeln: 03.12. – zwei gezielte Nachübersetzungen der bestätigten Befunde (s03, s05), Urteil blieb „hold" (Wehrdienst-Zitat, Reporterbericht als Direktzitat) → Publish-Freigabe angefordert statt Upload. TTS parallel: 1209 s (02.12.) / 1199 s (03.12.) statt 26–28 min, nur 53 s Providerwartezeit |
| 2026-12-04 | Studio-Upload repariert: Untertitel über den Dialog „Datei hochladen“ (Weiter im verschachtelten Dialog, Abbruch schließt erst diesen, dann den Editor, prüft danach, dass „Weiter“ klickbar ist). Live-Test mit privatem Testvideo + SRT: Untertitel „Türkisch“ veröffentlicht, Wizard bis „Fertig“, Video danach gelöscht. Entwürfe 30.11./02.12. auf Wunsch gelöscht, PublishJobs #2/#3 → `failed` (Notiz im Job). TTS-Laufzeiten 30.11.–03.12.: 1195/1173/1209/1199 s (`parallel_takes=4`). Tests: 4487 grün; 3 Altfehler unabhängig davon (`test_almanya24_e2e`, 2× `test_video_enhancements`) |
| 2026-12-03 | QA-Ursachen 28.11.–01.12.: alle vier Folgen hatten Adjudikation „hold", wurden wegen `block_on_hold: false` aber als freigegeben verbucht; am 30.11./01.12. kam das „hold" von der auf 12 000 Zeichen gekürzten Erzählung, am 28./29.11./01.12. von echten Sinnfehlern (Landesbehörde als „Federal", „kesintisiz emeklilik"), die nie nachübersetzt wurden, weil Whisper-Phantomtext im Abspann das Gate rot machte. Behoben: „hold" hält die Veröffentlichung an, bestätigte Befunde werden nachübersetzt, volle Erzählung, Vor-/Abspann-Transkript blockiert nicht, Übersetzungsregeln ergänzt |
| 2026-12-02 | Pilot vorbereitet: Platzhalter-Looks 2–10 entfernt; `publish` lädt eine Folge, deren Render die Moderatorin zeigt (`avatar_clip` in `render_manifest.json`), trotz `auto_publish` nicht selbst hoch, sondern fordert die Publish-Freigabe an; Bereitschaftsprüfung erkennt das (echter Lauf: 34 pass, 2 warning, 2 blocked – Rechte-Datei, Studio-Manifest) |
| 2026-12-02 | Bereitschaftsprüfung: Online-Teil auf HeyGen v3, bei Web-Bestellung Prüfung der Vorlagenvideos (echter Lauf: Front und Seite fertig); Stock-Avatar ohne Personen-Einwilligung, KI-Hinweis bleibt Pflicht; Profil `avatar_type: studio_avatar`. Offene Pilot-Blocker: Rechte-Datei, Studio aktivieren, Platzhalter-Looks, auto_publish. 1209 Tests grün. |
| 2026-12-02 | KI-Hinweis im Bild: `anchorgen` schreibt Pflicht und Text aus der Rechte-Datei ins Anker-Manifest, jede Moderationsszene trägt ihn oben links (Roboto Condensed 28 px, unter der Themenleiste); fehlt der Text trotz Pflicht, verweigert der Render. Wandschlagzeile und Zoom-Übergang nach Abgleich mit der Sendung vom 01.12. gestrichen (tagesschau: Bild ohne Text, harter Schnitt). Veralteter Publisher-Test an `publish_target: production` angepasst. 1199 Tests grün. |
| 2026-12-02 | Zweite Kamera: die Rückkehr der Moderatorin nach einem Bericht kommt aus der Seitenvorlage (eigener HeyGen-Auftrag, eigener Ledger-Eintrag mit der Seiten-ID, Szenen behalten den Look der Folge) und ist im Studio näher gefasst (Ausschnitt 1360×765). Ohne `side_look_id` bleibt alles frontal. 1111 Tests grün. |
| 2026-12-02 | Ein HeyGen-Auftrag pro Sendung: alle Moderationsszenen als eine Tonspur (PCM, 1 s Abstand, Teile mit der TTS-Pause), ein Ledger-Eintrag, ein Budget-Check; jede Szene bekommt Start und Länge im gemeinsamen Clip, der Compositor liest nur dieses Fenster (kein Neukodieren). Behebt nebenbei, dass Szenen mit mehreren Tonteilen nur einen Clip zeigten. Mit echtem Shirley-Clip geprüft (Fenster bildgenau). 1108 Tests grün. |
| 2026-12-02 | Sprechpause der Eröffnung: Manifest-Feld `moves.*.lead_in` (Kandidat 2,5 s); `anchorgen` setzt die Stille vor den HeyGen-Ton der Eröffnungsszene (Hash = Take + Pause, kein Doppelkauf), der Renderer vor den Kapitelton, Eröffnungsszene, Kapiteldauer, Zeitleiste und Untertitel rücken mit. 1049 Szenen-/Render-/Anker-/Studio-Tests grün. |
| 2026-12-02 | Studio als Kandidat im Repo (`assets/almanya24/studio/`, WebP, ≈ 1,4 MB) samt Builder; Eröffnungs-Kamerafahrt im Compositor (`moves`, Pillow-Bildpfad, 10 s Szene ≈ 80 s auf dem Pi wie die normale Szene; reiner ffmpeg-Graph brauchte > 6 min und füllte den Speicher, abgebrochen). Wandfugen auf halbe Stärke (Vergleich tagesschau). 754 Studio-/Szenen-/Anker-Tests grün. |
| 2026-12-01 | Moderatorin: Annie verworfen (wirkt künstlich), gewählt **Shirley** (gefilmter HeyGen-Studio-Avatar, stehend bis zum Knie, Avatar III). Vorlagen transparent: Front `85355ebb…`, Seite `bb920e41…` (je 1 Credit). Profil `look_01` = Shirley Front. Studio aus generiertem Studiofoto (Ideogram + Hochskalierung, ≈ 0,8 USD), Eröffnung als Kamerafahrt mit Tiefe und Schärfeverlagerung, Sprechbeginn nach 2,5 s Stille im HeyGen-Ton. Prototypen in `/tmp/a24`, noch nicht in der Pipeline. fal.ai-Guthaben (Flux) leer. |
| 2026-12-01 | Studio gegen echtes tagesschau-Standbild geprüft (lokal, nicht veröffentlicht): dort füllt das Themenbild die ganze Wand hinter dem Sprecher, kein Monitor. Bisheriger Entwurf (Platte + Monitor + Zoom) verworfen. HeyGen-Web exportiert WebM mit Alpha (Test „TEMPLATE Annie transparent“ `5feb7e94…`, 1 Credit). Zwei Compositor-Fehler gefunden und behoben: WebM-Alpha ging beim Dekodieren verloren (schwarzer Kasten), Perspektive-Ecken in falscher Reihenfolge (verzerrtes Wandbild); beide mit Pixel- bzw. Graph-Test. |
| 2026-12-01 | Avatar-Bildaufbau: Compositor legt im `opaque_mp4`-Modus den HeyGen-Clip unter die Bildwand (vorher hätte der Clip das Themenbild verdeckt); Studio-Manifest kennt virtuelle Kameras je Szenenvorlage (Ausschnitt + langsame Fahrt, subpixelgenau). Entwurf der Studio-Platte `assets/almanya24/studio/src/plate.html`, Probelauf total/halbnah/nah mit Annie. |
| 2026-12-01 | HeyGen über die Weboberfläche: `HeyGenWebService` bestellt Clips in AI Studio (Vorlage klonen → Audio tauschen → Absenden), Status/Download über die kostenlose v3-API. Headless Chromium mit SwiftShader (WebGL), Profil `data/heygen/browser-profile`. Test mit Kapitel 1 vom 30.11.: 29,9 s, 1080p, lippensynchron, 2 Credits (≈1 Credit/15 s, ≈0,05 USD/Sendung-Minute). Profil `tagesschau_tr`: `submit_via: web`, MP4/baked. Avatar bleibt aus (`ANCHOR_ENABLED=false`). |
| 2026-12-01 | HeyGen: Pro-Plan (Web, 1.000 Credits) + API-Key im Pi-`.env`, `/v3/users/me` 200. API rechnet separat über Wallet (Stand 0 USD). Stock-Avatare über `/v3/avatars` abrufbar. `heygen_readonly.py` (anchor-readiness --online) nutzt noch `/v2/avatars` – v1/v2 sind seit 31.10.2026 abgekündigt, Umstellung auf v3 nötig. |
| 2026-11-30 | Newsroom öffentlich unter https://almanya24.de (Entscheidung: öffentlich und indexierbar; automatisch freigegebene Entwürfe mit KI-Hinweis): Caddy → Vorschau-Server :8765, Impressum/Datenschutz statisch, `/_inceleme` `/_durum` hinter Login, sahimi.app/almanya24-dev leitet um. Blaues ALMANYA24-Farbschema + SVG-Logo (`84f73a6`); Künye-Texte aus `.env`. |
| 2026-11-30 | almanya24.de live: Strato-DynDNS (Cron alle 5 min, `~/almanya24-dns/`), Caddy-Block mit TLS, `www` leitet weiter; öffentliche Seiten mit relativen Links (auch weiter unter sahimi.app/almanya24/). Kanal-Links und Impressum-Hinweis auf almanya24.de umgestellt. |
| 2026-11-30 | Kanal-Auftritt: Name ALMANYA24, Banner, Profilbild, Wasserzeichen (`assets/almanya24/channel/`, `bc716e4`), türkische Beschreibung, Links (Website, Impressum, Datenschutz), Kontakt-E-Mail. Impressum-Seite live (https://sahimi.app/almanya24/impressum/). |
| 2026-11-30 | Studio-Upload Ende zu Ende getestet (privat, mit Untertiteln, 1:44 min; Testvideos gelöscht), Untertitel-Dialog repariert (`e20aa8c`). Dashboard-Schalter „YouTube" für die Sichtbarkeit neuer Uploads, Standard `unlisted` (`1cac60c`). M1 bis auf Kanal-Auftritt und API-Prüfung erledigt. |
| 2026-11-30 | Automatischer Upload über YouTube Studio (Browser auf dem Pi) statt API, bis das Kontingent kommt – Entscheidung des Betreibers, ToS-Risiko bewusst getragen. Profil: `auto_publish: true`, Ziel production, `nicht gelistet`, nur Folgen < 24 h. Folge 29.11. als hochgeladen eingetragen. Offen: einmalige Anmeldung `btcedu youtube-studio-login` auf dem Pi-Desktop. |
| 2026-11-30 | Erstes Video auf dem Kanal: Folge 29.11. von Hand über YouTube Studio hochgeladen, **nicht gelistet** (https://youtu.be/ggl-skCh9xs), mit Kapiteln, türkischen Untertiteln und KI-Kennzeichnung. API-Uploads warten weiter auf die Kontingent-Prüfung. Öffentliche Seiten unter https://sahimi.app/almanya24/ live. |
| 2026-11-30 | Entscheidungen: E1 bei der Übersetzung bleiben, E2 Avatar A als Pilot/B als Ziel, E3 Copilot CLI bleibt, Stotterprüfung nur Satzanfänge. Für den YouTube-Antrag: eigenständiges Upload-Skript `scripts/youtube_upload.py` (öffentlich), Installationsskript für die öffentlichen Seiten (`data/public/install-public-pages.sh`, braucht sudo). |
| 2026-11-30 | Stand geprüft: Pipeline 13.–29.11. ohne Fehlschlag, 2,75–4,24 USD/Folge, fertig 21:25–22:03 Uhr; YouTube-Kontingent weiter 0, öffentliche Seiten noch 401. Ausgerollt: TTS-Parallelisierung (M4), KI-Kennzeichnung beim Upload (`containsSyntheticMedia` + Hinweis in der Beschreibung), Koordinator mit festem Modell. Hängender Koordinator-Lauf vom 22.11. geschlossen. |
| 2026-11-22 | M4 TTS parallelisiert (`1150e69`): Messung der letzten 10 Folgen Median ≈ 26 min (3–42 min), davon ≈ 86 % Stotterprüfung (faster-whisper `small`, CPU), ≈ 8 % ffmpeg, nur ≈ 4 % ElevenLabs-Wartezeit. Jetzt 4 Teile parallel inkl. aller Prüfungen, max. 2 ElevenLabs-Anfragen, Ausgabe byte-identisch, Budget threadsicher, Notschalter `TTS_PARALLEL_TAKES=1`. Hochrechnung ≈ 16–17 min, Ziel < 10 min nicht erreicht (Haken bleibt offen). 177 Tests grün, `ruff` sauber, QA freigegeben mit Auflage: nicht im Sendefenster ausrollen, ersten Lauf überwachen. Übrige M4-Punkte blockiert: Avatar (E2), Textmodelle (E3), Hörprobe (kein Budget). |
| 2026-11-13 | Google Cloud „ana-haber“ geprüft: YouTube Data API v3 aktiv, OAuth-App „In Produktion“/extern, Desktop-Client vorhanden, Token auf dem Pi erneuerbar. **Blocker:** Kontingent „Queries per day“ = 0 → jeder API-Aufruf scheitert mit `quotaExceeded`; erhöhbar nur über das YouTube-API-Prüfformular (Betreiber). |
| 2026-11-12 | Ursache behoben, warum ein abgehakter Punkt im Dashboard offen aussah: Der Koordinator committet in den Worktree auf Zweig `roadmap`, das Dashboard las `docs/ROADMAP.md` aus dem Produktions-Checkout auf `main`, und abgeglichen wurde nur die Richtung main → Worktree (`ensure_worktree`). Zwei Änderungen: (1) `/api/roadmap` zeigt den **committeten** Stand des Zweigs (`git show roadmap:docs/ROADMAP.md`), solange dieser voraus ist, meldet `source`/`pending_commits` und blendet auf der Seite einen Hinweis ein — auch wenn nur ein Rollout aussteht; ein Zweig hinter `main` oder ein unfertiger Zwischenstand verdrängt den Checkout nie. (2) Der Abschluss-Hook übernimmt `roadmap` nach jedem erfolgreichen Lauf automatisch per `--ff-only`, aber nur bei **reinen** `docs/`-Änderungen (`git diff --raw --no-renames`: keine Umbenennung aus `btcedu/`, keine Symlinks, keine Submodule) und nur bei sauberen Arbeitsbäumen; Code bleibt an `./run.sh` gebunden und wird als ausstehender Rollout vermerkt. 30 Tests grün (`test_roadmap_agent.py`, `test_roadmap_routes.py`, `test_deploy_window.py`) plus 181 angrenzende, `ruff check` sauber, QA-Prüfung in zweiter Runde freigegeben. |
| 2026-11-12 | Push- und Deploy-Rechte für den Koordinator freigegeben: `git push` und `./run.sh` sind erlaubt, `sudo` bleibt gesperrt (`DENIED_TOOLS = ("shell(sudo)",)`). Als Ersatz für die menschliche Vorsicht schützt sich `run.sh` jetzt selbst — Abbruch zwischen 19:30 und 23:30 Uhr (Sendefenster, Override `ALLOW_BROADCAST_WINDOW=1`) und Abbruch, wenn es aus einem verlinkten Worktree gestartet wird (dort fehlen `.venv`/`.env`, der Lauf hätte die Erstinstallation ausgelöst). Alle ausführenden `sudo systemctl`-Aufrufe laufen mit `-n`, scheitern also sofort statt auf eine Passworteingabe zu warten; die Statusabfrage braucht gar kein `sudo` mehr. 14 Tests grün (`tests/test_deploy_window.py`, `tests/test_roadmap_agent.py`), `ruff check` sauber, QA-Prüfung in zweiter Runde freigegeben. |
| 2026-11-12 | Koordinator-Testläufe im Produktions-venv wieder möglich: Die Sperre kam nicht von fehlenden Rechten, sondern von der Pfadprüfung der Copilot CLI, die `.venv/bin/python` auf sein Symlink-Ziel unter `/usr` auflöst; der Starter übergibt jetzt `--allow-all-paths` (`67268fb`). |
| 2026-11-12 | Remote-Render „did not appear within 120s" behoben (M0): Ursache war das starre Suchbudget 20×6 s in `GitHubActionsClient.find_run()` — GitHub legt den Lauf nach `workflow_dispatch` asynchron an und brauchte unter Last länger, der Pi gab zu früh auf und renderte lokal (⌀ 25 min). Jetzt Poll-Schleife mit Deadline (Default 420 s, `GITHUB_RENDER_RUN_LOOKUP_TIMEOUT`) und Backoff 3→30 s, Zuordnung über Marker plus `created_after`, transiente Listing-Fehler toleriert, Fehlermeldung nennt Repo, Workflow, Ref, Wartezeit und ob die Workflow-Datei auf dem Ref existiert. Lokaler Rückfall unverändert. 91 Tests grün (`tests/test_github_actions_service.py`, `test_remote_render.py`, `test_config.py`; 4 Flask-Importfehler umgebungsbedingt), `ruff check` sauber, QA-Prüfung freigegeben. |
| 2026-11-12 | WhatsApp wieder gekoppelt (seit 19.10. getrennt): Ursache veraltete WhatsApp-Web-Version im Dienst, jetzt live von web.whatsapp.com; abgelaufene QR-Codes werden nicht mehr angezeigt; Signal-Schlüssel nicht mehr im Systemprotokoll. Vorgemerkte Antwort zugestellt. |
| 2026-11-12 | Koordinator über WhatsApp: Selbst-Chat → `btcedu roadmap-chat inbound`, Antwort per WhatsApp, Gedächtnis `data/roadmap-chat/memory.md` (Test: Begriff „die Sendung“ nach neuem Gespräch korrekt aufgelöst), Live-Anzeige je Agent auf der Fahrplanseite. Fehlermeldungen aus (`NOTIFY_WHATSAPP_FAILURES=false`). Zustellung wartet auf neue WhatsApp-Verknüpfung. |
| 2026-11-12 | Ausgerollt: Fahrplanseite und Koordinator-Chat im Dashboard (`/dashboard/roadmap`), Agententeam unter `.github/agents/`. Koordinator-Testlauf über denselben Codepfad wie das Dashboard: Antwort nach 17 s, Exit 0, keine Dateiänderung. |
| 2026-11-12 | Bestandsaufnahme: Pipeline stabil, ≈ 3,30 USD/Folge, fertig 21:37–22:42; kein YouTube-Upload bisher; Avatar blockiert; Newsroom nur Vorschau (200 Artikel). Fahrplan angelegt, Agent-Anleitungen korrigiert, Copilot-Session-Flut behoben (`999f4fd`), 8.948 alte Pipeline-Sessions gelöscht. |
