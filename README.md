# mistral-ocr-azure

Ein kleiner Docker-Dienst, der die **Azure AI Document Intelligence API** so weit nachbildet,
wie **paperless-ngx (≥ 3)** sie für Remote-OCR nutzt, und die eigentliche Texterkennung von
**Mistral OCR** erledigen lässt. Paperless bekommt ein durchsuchbares PDF mit unsichtbarem
Textlayer zurück, dessen Text an der Stelle liegt, an der er auf der Seite steht.

- **Drop-in für Paperless:** Es reicht, `PAPERLESS_REMOTE_OCR_ENDPOINT` auf diesen Dienst zu setzen.
- **Nur was nötig ist, geht in die OCR:** Seiten, die schon maschinenlesbaren Text haben, bleiben
  unverändert und werden nicht an Mistral geschickt. Auf gemischten Seiten (digitaler Text plus
  eingebetteter Scan) wird nur der Teil ohne Textlayer ergänzt.
- **Positionstreuer Textlayer:** Mistral liefert Absatz-Boxen. Darin erkennt der Dienst lokal die
  einzelnen Textzeilen und legt den Text zeilengenau und auf Zeilenbreite gestreckt unsichtbar darüber.

## Schnellstart mit paperless-ngx

```yaml
services:
  mistral-ocr:
    build: https://github.com/<dein-user>/mistral-ocr-azure.git   # oder lokaler Pfad
    restart: unless-stopped
    environment:
      MISTRAL_API_KEY: ${MISTRAL_API_KEY}
      API_KEY: ${OCR_API_KEY}          # frei wählbar, muss zu Paperless passen

  webserver:
    # ... bestehende paperless-ngx Konfiguration ...
    environment:
      PAPERLESS_REMOTE_OCR_ENGINE: azureai
      PAPERLESS_REMOTE_OCR_ENDPOINT: http://mistral-ocr:8000
      PAPERLESS_REMOTE_OCR_API_KEY: ${OCR_API_KEY}
```

Siehe auch [`docker-compose.example.yml`](docker-compose.example.yml) und [`.env.example`](.env.example).

Hinweise zu Paperless:
- `PAPERLESS_REMOTE_OCR_ALLOW_INTERNAL_ENDPOINTS` muss `true` sein (Standard), damit Paperless
  einen Docker-internen Hostnamen ansprechen darf.
- Mit `PAPERLESS_REMOTE_OCR_MODE=workflow_only` geht nur an diesen Dienst, was ein Workflow freigibt.
- Bei `PAPERLESS_OCR_MODE=auto` schickt Paperless rein digitale PDFs gar nicht erst zur Remote-OCR.
  Alles, was trotzdem ankommt, prüft dieser Dienst seitenweise noch einmal selbst.

## Konfiguration

| Variable | Standard | Bedeutung |
|---|---|---|
| `MISTRAL_API_KEY` | – | **Pflicht.** API-Key von Mistral. |
| `API_KEY` | leer | Schlüssel, den Clients als `Ocp-Apim-Subscription-Key` senden müssen. Leer = keine Prüfung. |
| `MISTRAL_MODEL` | `mistral-ocr-latest` | OCR-Modell. Für Absatz-Boxen wird OCR 4 oder neuer benötigt. |
| `MISTRAL_BASE_URL` | `https://api.mistral.ai` | API-Basis-URL. |
| `MISTRAL_TIMEOUT` | `300` | Timeout pro Mistral-Aufruf in Sekunden. |
| `MISTRAL_INLINE_MAX_BYTES` | `20971520` | Größere Dokumente werden über die Files-API hochgeladen statt als Base64 gesendet. |
| `MIN_PAGE_CHARS` | `20` | Ab so vielen Zeichen gilt eine Seite als „hat Text“. |
| `IMAGE_AREA_THRESHOLD` | `0.10` | Bilder ab diesem Flächenanteil der Seite werden auf fehlenden Text geprüft. |
| `GRAPHICS_INK_MIN` | `150` | Seiten mit Textlayer gehen trotzdem in die OCR, wenn nach Entfernen des echten Texts noch so viel Tinte (in pt², ohne lange Linien und ohne Flächen unter vorhandenen Wörtern) übrig bleibt, z. B. Briefkopf als Grafik, Logo, Stempel. `0` schaltet die Prüfung ab. |
| `FORCE_OCR` | `false` | Vorhandenen Text ignorieren und jede Seite per OCR verarbeiten. |
| `FONT_PATH` | leer | Eigene TTF/OTF-Schrift für den Textlayer. Standard ist Noto Sans (Latein, Griechisch, Kyrillisch). |
| `MAX_CONCURRENT_JOBS` | `2` | Parallel verarbeitete Dokumente. |
| `RESULT_TTL_SECONDS` | `3600` | Ergebnisse, die niemand abholt, werden nach dieser Zeit gelöscht. |
| `LOG_LEVEL` | `INFO` | Log-Level. |
| `DEBUG` | `false` | Debug-Modus, siehe unten. |
| `DEBUG_KEEP` | `20` | Im Debug-Modus: so viele Dokumente bleiben gespeichert. |
| `WORK_DIR` | `/tmp/mistral-ocr-azure` | Ablage der Debug-Dokumente (nur im Debug-Modus genutzt). |

## So funktioniert es

1. **Eingang:** `POST /documentintelligence/documentModels/prebuilt-read:analyze` mit `base64Source`
   (wie das Azure-SDK sendet) oder mit dem Dokument als Roh-Body. Bilder (PNG, JPEG, TIFF, BMP, GIF, WebP)
   werden zuerst in ein PDF umgewandelt. Antwort: `202` plus `Operation-Location`.
2. **Seitenanalyse:** Für jede Seite wird der vorhandene Textlayer gelesen. Eine Seite braucht OCR, wenn
   - sie fast keinen Text hat, aber Bilder oder Vektorgrafik enthält,
   - ihr Text unlesbar ist (z. B. Schriften ohne Unicode-Zuordnung), oder
   - ein großes Bild darauf liegt, über dem kein Text liegt (eingebetteter Scan), oder
   - nach dem Entfernen aller echten Texte noch Text-artige Grafik übrig ist (Briefkopf als Bild oder
     Vektorpfade, Logos, Stempel). Dafür wird eine Kopie des Dokuments ohne Text gerendert; lange
     Linien (Tabellenrahmen) und Flächen unter vorhandenen Wörtern zählen nicht.
3. **OCR:** Nur diese Seiten werden als eigenes PDF an Mistral geschickt (`include_blocks=true`). Seiten,
   die schon brauchbaren Text haben, gehen **ohne** diesen Text raus, Mistral sieht also nur den fehlenden Teil.
4. **Textlayer:** Für jeden Mistral-Block wird geprüft, ob an dieser Stelle schon Text liegt. Wenn ja, wird er
   übersprungen. Sonst rendert der Dienst den Bereich, findet die Textzeilen über ein Helligkeitsprofil,
   verteilt die Wörter des Blocks auf diese Zeilen (die Zeilensuche läuft auf der Kopie ohne Text) und schreibt sie unsichtbar (Render-Modus 3) mit
   passender Höhe und Breite. Gedrehte Seiten (`/Rotate`) werden berücksichtigt.
5. **Ergebnis:** `GET …/analyzeResults/{id}` liefert Status und `analyzeResult.content` (Volltext), und
   `GET …/analyzeResults/{id}/pdf` liefert das durchsuchbare PDF.

**Grenzen:** Mistral liefert keine Wortkoordinaten. Die Position stimmt pro Zeile meist auf wenige Punkt
genau, innerhalb der Zeile werden die Wörter gleichmäßig auf die Zeilenbreite verteilt. Bei Tabellen mit
vielen Spalten oder sehr eng stehenden Zeilen ist die Zuordnung gröber. Für Suche, Markieren und
Kopieren reicht das in der Praxis.

## Datenhaltung und Debug-Modus

**Normalbetrieb (`DEBUG=false`, Standard):** Dokumente und Ergebnisse liegen nur im Arbeitsspeicher und
werden gelöscht, sobald Paperless das fertige PDF abgeholt hat (bei einem Fehler, sobald Paperless den
Fehlerstatus gelesen hat). Ergebnisse, die nie abgeholt werden, verschwinden nach `RESULT_TTL_SECONDS`.
Es wird nichts auf die Platte geschrieben; beim Start werden Reste älterer Versionen und Debug-Daten in
`WORK_DIR` entfernt. Die Debug-Seiten antworten mit 404.

An Mistral gehen Dokumente bis 20 MB direkt im Request (Base64). Größere werden über die Files-API
hochgeladen und direkt nach der OCR dort wieder gelöscht.

**Debug-Modus (`DEBUG=true`):** Zusätzlich bleiben die letzten `DEBUG_KEEP` Dokumente, aus Paperless und
aus Uploads, in `WORK_DIR/debug` liegen: Original, Ergebnis-PDF, Seitenanalyse, Text und Log. Wer sie über
einen Neustart hinweg behalten will, hängt `WORK_DIR` als Volume ein, z. B.
`- ocr-debug:/tmp/mistral-ocr-azure`. Ein neues benanntes Volume übernimmt den richtigen Besitzer aus dem
Image. Bei einem Bind-Mount muss der Ordner auf dem Host dem Container-User gehören:
`sudo chown -R 10001:10001 <ordner>`. Kann der Dienst nicht schreiben, steht das beim Start im Log.

Unter `http://<host>:8000/debug` gibt es dann eine Oberfläche, **ohne API-Key**:

- **Dokumente:** PDF oder Bild hochladen (optional mit FORCE_OCR für diesen Durchlauf) oder ein
  gespeichertes Dokument aus der Liste öffnen. Gezeigt werden Ergebnis-PDF und Original zum Öffnen und
  Herunterladen, pro Seite OCR oder vorhandener Text samt Grund, jede Seite als Bild mit den Textzeilen als
  Boxen (orange: per OCR ergänzt, grün: vorhandener Text; Maus darüber zeigt den Text), der Text pro Seite,
  der Gesamttext, wie ihn Paperless bekommt, und das Log dieses Dokuments.
- **Logs:** die letzten 2000 Log-Zeilen des Dienstes, laufend aktualisiert.

Der Debug-Modus ist zum Einrichten und Prüfen gedacht. Da die Seiten keinen Schlüssel verlangen, sollte der
Port dann nur im eigenen Netz erreichbar sein.

## Entwicklung

```bash
pip install -r requirements-dev.txt
pytest
```

Die Tests laufen ohne Mistral-Key: Sie erzeugen Beispiel-PDFs (Scan, digital, gemischt, gedreht) und
simulieren die Mistral-Antwort. `tests/test_e2e_azure_sdk.py` ruft den Dienst mit dem offiziellen
Azure-SDK genau so auf wie paperless-ngx.

Lizenz-Hinweis: PyMuPDF steht unter der AGPL-3.0.
