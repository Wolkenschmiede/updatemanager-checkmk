# Änderungen

## 0.6.1

- **Labor zurücksetzen (f → r)** fragt jetzt, was zurückgesetzt wird:
  - **Checkmk-Site** wie bisher – liegt die gewünschte Version in keinem Repo mehr, wird sie beim Hersteller geladen
    (Signatur geprüft) und für den Rollback in Repo 1 bereitgestellt (vorher: „liegt in keinem Repo mehr –
    Zurücksetzen nicht möglich“).
  - **Betriebssystem** auf den Produktivstand oder einen älteren Stand derselben Major-Version – alle Pakete auf
    dessen Version, auch Downgrades (`lab-reset-os`). Ältere Major-Version nur per Snapshot der VM.
  - **nur bereitstellen:** Checkmk-Version für einen späteren Rollback nach Repo 1 laden (`provide checkmk VERSION`).
    Bereitgestellte Versionen sind kein Release-Kandidat und bleiben mindestens 7 Tage, solange installiert immer.
- **Was im Labor installiert ist, bleibt:** Der automatische Labortest testet nur Versionen, die neuer sind als im
  Labor installiert. Zurück geht es nur von Hand oder durch den Rollback eines fehlgeschlagenen Labortests.
- OS-Upgrade: Der automatische Labortest läuft, sobald es die **Checkmk-Version des Labors** für das neue OS gibt.
  Fehlt eine Version nur für Kunden oder den Master (z. B. 2.5.0 für Ubuntu 26.04), steht das als Hinweis beim
  Upgrade-Weg – deren eigenes Upgrade bleibt gesperrt, bis sie auf einer Version sind, die es für beide gibt.

## 0.6.0

- **OS-Upgrades (neue Major-Version des Betriebssystems)** wie bei Checkmk: Repo 1 → Labortest → deine Prüfung →
  Freigabe → Wartungsfenster.
  - Der Repo-Sync erkennt neue Major-Versionen, legt einen Upgrade-Weg (immer ein Schritt) und das neue OS als eigenes
    Profil an, spiegelt es mit den Paketen der Systeme mit dem alten OS und lädt die laufenden Checkmk-Versionen dafür.
  - Labortest automatisch nach dem Repo-Sync auf EINEM Labor-System mit dem alten OS (bevorzugt mit Site); es bleibt
    danach auf dem neuen OS. Mehrere Labor-Systeme mit verschiedenen Betriebssystemen werden passend genutzt.
  - Freigabe immer von Hand, für ausgewählte Systeme (alle vorausgewählt, später ergänzbar), Zurückziehen für noch
    nicht umgestellte Systeme. Signiertes Freigabe-Protokoll, Teams-Karten.
  - Im Wartungsfenster nach OS- und Checkmk-Updates: ein System nach dem anderen, Kunden zuerst, der Master zuletzt
    (nur ohne Fehler davor), nur mit genug Restzeit (90 min), Stopp beim ersten Fehler.
  - Je System: Vorprüfung, altes OS aktualisieren, Probelauf ohne Änderung, Site sichern/stoppen, Checkmk-Paket
    tauschen (Checkmk-Vorgabe für Distributions-Upgrades), Upgrade, Neustart, Site prüfen.
  - Wege: apt (Ubuntu, Debian), Leapp (RHEL `--no-rhsm`, Oracle Linux, AlmaLinux/CentOS Stream über ELevate),
    zypper dup (openSUSE Leap). Rocky Linux und SLES 15 → 16: Meldung, nur von Hand.
  - Menü **f → u**, Weboberfläche *Freigaben → OS-Upgrades*, Befehl `os-upgrade`, Wartet auf dich, Vorschau des
    Wartungsfensters, Checkmk-Service *Updatemanager OS-Versionen*.
- **Vorbereitung:** installiert das Hilfsprogramm `/usr/local/sbin/updatemanager-osupgrade` (nur feste Aktionen) und
  erlaubt es per sudo. Für OS-Upgrades alle Systeme einmal neu vorbereiten.
- Checkmk-Pakete für das neue OS bleiben beim Aufräumen erhalten, solange Systeme mit dem alten OS sie brauchen.

## 0.5.5

- **Wartungsfenster-Vorschau stimmt wieder:** „Checkmk-Update für N Site(s)“ (Hauptmenü, Übersicht, Checkmk-Service)
  wird nach jedem Repo-Sync und mit **a) Aktualisieren** aus dem aktuellen Inhalt von Repo 2 neu berechnet. Bisher
  blieb der Plan des letzten Checkmk-Laufs stehen, auch wenn Repo 2 inzwischen keine passende Version mehr hatte.
- Beschriftung **„Checkmk-Major automatisch“** statt „Major automatisch“ (Status-Übersicht, Einstellungen,
  Assistent): die Einstellung gilt nur für Checkmk-Zweige, nie für OS-Major-Upgrades.
- Hilfe: Ablauf für ein OS-Major-Upgrade von Hand (z. B. Ubuntu 24.04 → 26.04) mit Checkmk.

## 0.5.4

- **Hauptmenü a) Aktualisieren** (Weboberfläche: Übersicht → Aktualisieren, Befehl `refresh`): prüft alle Systeme
  per SSH (Vorprüfung: Verbindung, sudo, Uhrzeit, Tunnel) und liest den Stand neu ein.
- **„Wartet auf dich“ räumt sich selbst auf:** Ist ein Lauf nur an der Vorprüfung gescheitert (z. B. weil die
  Uhrzeit nicht stimmte), verschwindet „letzter Lauf mit Fehler“, sobald eine spätere Vorprüfung dieses Systems
  erfolgreich war. Echte Update-Fehler bleiben bis zum nächsten erfolgreichen Lauf derselben Art stehen.

## 0.5.3

Labortest so, wie man im Labor arbeitet: erst technisch prüfen, dann selbst prüfen, dann freigeben.

- **Die getestete Version bleibt im Labor installiert, und der nächste Test startet von dort.** Bisher wurde die
  Labor-Site vor jedem Checkmk-Test auf den Stand der Kunden (Produktivstand) zurückgesetzt. Jetzt wird ab dem im
  Labor installierten Stand getestet; die nächste neue Version wird darüber installiert, die alte entfernt
  (`omd cleanup`). Zurückgesetzt wird nur noch, wenn das Labor schon auf der Version oder neuer steht. Das alte
  Verhalten gibt es weiter als Einstellung (Menü f → 7, Befehl `labtest checkmk VERSION --produktiv`).
- **Rollback bei fehlgeschlagener technischer Prüfung:** Laufen nach dem Update nicht alle Dienste, stimmt die Version
  nicht oder antwortet die Weboberfläche nicht, geht die Labor-Site automatisch zurück auf den Stand vor dem Update
  (abschaltbar, z. B. um den Fehler im Labor zu untersuchen).
- **Labor zurücksetzen von Hand:** Menü f → r, Weboberfläche Freigaben → Labor → „Labor zurücksetzen“, Befehl
  `lab-reset [vorher|produktiv|VERSION]` – z. B. wenn bei den eigenen Tests im Labor etwas kaputtgegangen ist.
- **Klare Meldungen:** Teams-Karte „Labor: technische Prüfung bestanden – Checkmk …“ mit dem Hinweis, dass die
  Version im Labor installiert bleibt, und dem nächsten Schritt „Bereit für deine Prüfung im Labor und die Freigabe
  (von Hand)“. Status in Menü und Weboberfläche: „technische Prüfung bestanden“.
- Einstellung `labtest.reset` (bis 0.5.2) wird durch `labtest.start` (`labor` | `produktiv`) und
  `labtest.rollback` ersetzt; bestehende Konfigurationen werden auf `labor` umgestellt.

## 0.5.2

Fehlerbehebungen nach dem ersten Einsatz von 0.5.1.

- **Repo 1 zeigte nach der Umstellung noch den freigegebenen OS-Stand** (Menü f, `releases`, Weboberfläche) und bot
  ihn unter „Freigeben“ an. Ursache: Bei leerem Repo 1 wurde der zuletzt gemerkte Stand angezeigt. Jetzt wird
  „leer“ von „gerade nicht lesbar“ (aptly durch einen laufenden Sync belegt) unterschieden; nur im zweiten Fall
  gilt der gemerkte Stand. Die Umstellung frischt den gemerkten Stand außerdem selbst auf.
- Freigeben und Testergebnis bieten nur noch Offenes aus Repo 1 an; ist Repo 1 leer, steht das dort im Klartext.
  In der Weboberfläche erscheinen die Knöpfe ebenfalls nur bei offenen Einträgen.
- Checkliste: bei abweichender Uhrzeit ein Hinweis zur Zeitquelle statt „Verbindung testen“; fehlt Repo 1 in den
  Paketquellen, der Weg zum erneuten Vorbereiten.
- Menüs: nur Enter zeigt keine Meldung „Ungültige Auswahl“ mehr.
- Vorbereitungs-Skript: Abschlusszeile nennt den Menüweg ab 0.5.1 (Menü 2 → System → 3).

Aus der Gesamtprüfung:

- **Sicherheit bei „Repo nicht lesbar“** (aptly z. B. durch einen parallelen Zugriff belegt): Die Freigabe leert
  Repo 1 dann nicht, der Labortest bricht sauber ab statt Repo 1 hinterher zu leeren, und ein „erster Stand“ wird
  nur automatisch übernommen, wenn Repo 2 für dieses Betriebssystem sicher leer ist und es noch nie eine Freigabe
  gab – vorher konnte ein Lesefehler im ungünstigsten Fall zu einer ungetesteten Freigabe führen.
- Einheitliche Begriffe in allen Meldungen, Menüs, Teams-Karten und Checkmk-Services: „Repo 1 (Test)“ und
  „Repo 2 (Freigabe)“; Kanäle überall „nur Freigegebenes“ und „auch Ungetestetes“ (auch in den Dialogen zum Anlegen
  von Kunden und Master und in der Weboberfläche).
- Zeitplan: Wochentage deutsch („Mi 16.12. 05:30“ statt „Wed …“), unabhängig von der Spracheinstellung des Servers.
- Labortest-Liste: OS-Stände lesbar („Ubuntu 24.04 · Stand 15.12.2026 05:30“).
- Weboberfläche: Hinweis zum Vorbereiten nennt den aktuellen Menüweg.
- README: Abschnitt „Erst testen, dann freigeben“ mit neuer Grafik, aktualisierte Architekturgrafik, neue Screenshots,
  Terminal-Menü, Aktualisieren auf eine neue Version.

## 0.5.1

Bedienung überarbeitet – Terminal und Weboberfläche sollen auch beim ersten Mal ohne Handbuch verständlich sein.
Dazu eine klarere Aufteilung der beiden Repos.

**Repo 1 und Repo 2**

- **Repo 1 (Test) enthält nur noch Ungetestetes.** Mit der Freigabe wandert eine Checkmk-Version bzw. ein OS-Stand
  nach Repo 2 und wird in Repo 1 entfernt (gilt dann als getestet). Gibt es für ein Betriebssystem nichts Neues,
  ist Repo 1 dafür leer (signierter, leerer Stand – die Paketquellen der Systeme bleiben gültig).
  Beim ersten Lauf nach dem Update wird Repo 1 einmalig aufgeräumt; Repo 2 bleibt unverändert.
- **Labor-Systeme und Kanal „auch Ungetestetes“ bekommen beide Repos**: Repo 2 über `127.0.0.1:3142`, Repo 1 über
  den neuen Tunnel-Port `127.0.0.1:3143` (Einstellung `repo.test_tunnel_port`). Diese Systeme **einmal neu
  vorbereiten** – die Vorprüfung meldet sonst „Repo 1 fehlt in den Paketquellen“.
- **Erster Stand**: Hat ein Betriebssystem noch keinen Stand in Repo 2, wird der erste Stand automatisch übernommen.
- Labortest: Ausgangsstand aus Repo 2, getestet wird der Stand aus Repo 1; danach wird Repo 1 genau wie vorher
  zurückgestellt (auch leer).
- Aufräumen: eine Checkmk-Version, die in keinem Repo mehr liegt (auch zurückgezogene), wird aus der Ablage gelöscht.

**Terminal**

- **Hauptmenü nach Aufgaben**: 1 Übersicht · f Freigaben · 2 Systeme · 3 Updates jetzt · 4 Zeitplan ·
  5 Einstellungen · 6 Logs. Ganz oben **„Wartet auf dich“** (offene Freigaben, fehlgeschlagene Tests, Einrichtung,
  neue OS-Major-Versionen – jeweils mit dem Menü, in dem es weitergeht) und das nächste Wartungsfenster.
- **Menü f Freigaben**: Repo 1 und Repo 2 untereinander, je Eintrag Status und nächster Schritt in einem Satz;
  1 Freigeben · 2 Labortest · 3 Testergebnis · 4 Zurückziehen · 5 Regeln · 6 Aufbewahrung ·
  7 Labortest-Einstellungen · 8 ältere Stände/Verlauf · x Export/Import. Liegt etwas (vorübergehend) in beiden
  Repos, steht es in beiden Listen mit Markierung.
- **Menü 2 Systeme**: Master, Kunden und Labor-Systeme in einer Tabelle (Rolle, Adresse, OS, Checkmk, Kanal,
  Verbindung); **n** Kunde, **l** Labor-System anlegen.
- **Menü 5 Einstellungen** bündelt Repository & Spiegel, SSH, Benachrichtigungen, Weboberfläche, Update-Server und
  Werkzeuge (Edition wechseln, Labormodus).
- **Voreinstellungen für die Freigabe-Regeln** (Sicher · Automatisch nach Labortest · Alles von Hand · Ohne Test),
  die Regeln im Detail bleiben einstellbar.
- **?** in jedem Menü erklärt die Punkte; Menüpunkte mit kurzer Beschreibung.
- Neue Befehle: `todo` (Was wartet auf dich?), `releases --alle` (auch ältere Stände und Verlauf).
- Alle Texte mit Umlauten; Verweise auf Menüs überall an die neue Struktur angepasst.

**Weboberfläche**

- Navigation: Übersicht · Freigaben · Systeme · Läufe & Logs · Zeitplan · Einstellungen · Hilfe.
- Übersicht: **„Wartet auf dich“** mit Sprung zu den Freigaben und dem nächsten Wartungsfenster.
- Freigaben mit Reitern **Repo 1 & Repo 2** (beide Repos untereinander, Knöpfe je Eintrag), **Labor**,
  **Export & Import**, **Regeln** (Voreinstellungen + Details).
- **Systeme** zeigt Master, Kunden und Labor-Systeme zusammen; das Repository steht jetzt unter
  **Einstellungen → Repository & Spiegel**.
- Kanäle heißen „nur Freigegebenes“ und „auch Ungetestetes“.

## 0.5.0

Etappe 4 – damit ist das Konzept Test-Repo/Freigabe-Repo komplett.

- **Weboberfläche: Seite Freigaben** – Inhalt beider Repos mit Status, Labortest-Details, Freigabe (wer/wann/mit
  oder ohne Test), betroffenen Systemen und nächstem Schritt; Knöpfe Freigeben (ohne Test nur mit Bestätigung und
  Begründung), Zurückziehen, Labortest, Testergebnis, Verlauf; Regeln, Labortest, Teams-Meldungen und Aufbewahrung
  einstellbar; Zähler in der Navigation; Hinweis auf der Übersicht
- **Labor-Systeme und Update-Kanal in der Weboberfläche**: anlegen, bearbeiten, (de)aktivieren, löschen;
  Kanal „Freigegeben“/„Sofort“ je Kunde und Master
- **Checkmk-Paket hochladen** (Weboberfläche) ins Test- oder Freigabe-Repo – mit Signaturprüfung; Upload in Blöcken
  mit Fortschritt
- **Export** `repo-export`: Freigabe- oder Test-Repo, wahlweise ein Betriebssystem und/oder nur Checkmk, als tar
  oder tar.gz – mit signiertem Manifest, signierten Prüfsummen, Schlüsseln und README; Download in der
  Weboberfläche, die letzten 5 bleiben
- **Import** `repo-import`: sicheres Entpacken, Signatur des Manifests (eigene Schlüssel oder `--schluessel`),
  Prüfsummen, Herstellersignatur je Checkmk-Paket, signierte Paketliste je OS-Stand (apt) bzw. repomd-Signatur und
  Herstellersignatur (rpm); Ziel Test-Repo oder direkt Freigabe-Repo
- Als „wer“ steht bei Freigaben aus der Weboberfläche der angemeldete Benutzer
- Terminal: Menü **f → x** (Export/Import)

## 0.4.8

Etappe 3 auf dem Weg zu 0.5.0: **Labortest und Benachrichtigungen**.

- **Labor-Systeme** (Menü **l → 1**): VMs wie beim Kunden, bekommen alles aus dem Test-Repo, werden nie im
  Wartungsfenster aktualisiert. Erscheinen in Status, Vorprüfung, Erfassung und Checkliste
- **Labortest** automatisch nach jedem Repo-Sync (oder `labtest`, Menü **l → 2**): OS-Stand bzw. Checkmk-Version
  genau wie im Wartungsfenster einspielen, vorher die Labor-Site auf den Produktivstand zurücksetzen (Basis-Backup,
  auch über Zweige), danach prüfen: Dienste der Site, Version, Weboberfläche, optional REST-API, keine offenen
  Updates. Ergebnis → *Test bestanden/fehlgeschlagen*; nicht testbar → Status bleibt, erneuter Versuch beim
  nächsten Sync; hängengebliebene Tests werden erkannt
- Mit Labor-System bleibt der Produktivstand im Test-Repo (Ausgangsstand für den Test)
- **Teams sofort** (Menü **b → 7**, unabhängig von „nur bei Problemen“): neue Stände im Test-Repo mit betroffenen
  Systemen, Paketen/Kernel und nächstem Schritt; Ergebnis jedes Labortests; Erinnerung, wenn eine Freigabe länger
  als *N* Tage wartet; **neue OS-Major-Version** je System (kein Upgrade, nur Hinweis – auch `os-majors`, Status)
- Checkmk-Services *Updatemanager Freigaben* (WARN bei fehlgeschlagenem Test oder langer Wartezeit) und
  *Updatemanager OS-Versionen*
- Ältere, nie getestete OS-Stände gelten als ersetzt, sobald ein neuer Stand im Test-Repo liegt
- Neue Befehle: `labtest [checkmk VERSION | os PROFIL [STAND]]`, `lab-systems`, `os-majors`;
  `prepare NAME` kennt Labor-Systeme
- Der Labormodus (Kunden-Testsysteme zurücksetzen) liegt jetzt unter **l → 4/5**

## 0.4.7

Etappe 2 auf dem Weg zu 0.5.0: **Test-Repo (Repo 1) und Freigabe-Repo (Repo 2)**.

- Der tägliche Sync lädt neue Checkmk-Versionen und OS-Stände ins Test-Repo; zu den Kunden kommt nur, was im
  Freigabe-Repo liegt. Zwei Schlüssel: Test-Schlüssel (neu, mit Passphrase) und Freigabe-Schlüssel (der bisherige)
- Freigabe manuell (Menü **f**, `release`, Weboberfläche folgt) oder automatisch: Regeln `manuell`, `nach_test`,
  `ungetestet` mit einstellbarer Wartezeit, getrennt für Checkmk und je Betriebssystem; Major-Versionen standardmäßig
  nur manuell
- Bei der Freigabe: erneute Prüfung der Herstellersignatur und der SHA256 der getesteten Datei, Signatur mit dem
  Freigabe-Schlüssel, signiertes Freigabe-Protokoll unter `freigaben/`
- Freigabe zurückziehen (`revoke`), Testergebnis von Hand (`test-result`), Paket selbst getestet direkt ins
  Freigabe-Repo (`checkmk-import --repo freigabe`)
- Kanäle je Kunde und für den Master: „Freigegeben“ (Standard) oder „Sofort“ (Test-Repo, ungetestet). Der Tunnel
  zeigt je Kanal auf das passende Repo; das Vorbereitungs-Skript hinterlegt nur die passenden Schlüssel; die
  Vorprüfung meldet Abweichungen. Der Master wird nie neuer als die Remote Sites
- Aufbewahrung je Repo: Anzahl Checkmk-Versionen und OS-Stände sowie Höchstalter (ersetzt `repo.keep_snapshots`)
- Unveränderte Spiegel erzeugen keinen neuen Stand mehr
- rpm: Repo-Metadaten der OS-Spiegel werden mit dem Schlüssel des jeweiligen Repos signiert (`repo_gpgcheck=1`)
- Umstellung beim ersten Lauf automatisch: bisheriger Inhalt gilt als freigegeben, Test-Repo wird angelegt

## 0.4.6

Etappe 1 auf dem Weg zu 0.5.0 (Test- und Freigabe-Repo): **nur Pakete mit gültiger Herstellersignatur**.

- Checkmk-Signaturprüfung ist Pflicht – der Schalter `checkmk.verify_signature` entfällt (wird beim Laden entfernt)
- Downloads landen erst in einer Quarantäne (`<repo>/quarantaene`) und kommen nur mit gültiger Signatur in die Ablage
- Bestandsprüfung bei jedem Repo-Sync: Ablage und veröffentlichte Kopien aller Checkmk-Pakete; veränderte Dateien
  werden aussortiert, aus dem Repo genommen und frisch beim Hersteller geladen
- Unmittelbar vor jedem Checkmk-Update und Editionswechsel wird die veröffentlichte Datei erneut geprüft
- rpm-Spiegel (RHEL-Familie, SUSE): jedes Paket wird mit `rpmkeys` gegen die Herstellerschlüssel geprüft; mit einem
  ungültigen Paket wird der neue Stand nicht veröffentlicht. Schlüssel je Profil (Adresse oder Import), Fingerabdruck
  wird beim ersten Laden festgehalten
- rpm-Zielsysteme prüfen auch die Signatur von Checkmk (`gpgcheck=1` im Checkmk-Repo, Schlüssel kommt mit dem
  Vorbereitungs-Skript); zypper importiert Schlüssel nicht mehr automatisch (`--gpg-auto-import-keys` entfernt)
- Abgelehnte Pakete werden sofort per Teams gemeldet (unabhängig von „nur bei Problemen“) und als Checkmk-Service
  *Updatemanager Signaturen* angezeigt
- Neue Befehle: `verify-repo`, `checkmk-import DATEI`, `vendor-keys`
- Korrektur: Die Prüfung des Update-Servers (Menü 9 → 1) zeigte den Zeitplan seit 0.4.4 fälschlich als inaktiv
- Automatische Tests unter `tests/` (`python3 -m unittest discover -s tests -t .`)

## 0.4.5

- Einrichtung in einem Durchgang: Nach den Einstellungen erledigt der Assistent Update-Server, REST-API-Test,
  Vorbereitung von Master und Kunden (per Admin-Login), ersten Repo-Sync, Verbindungstest und Zeitplan –
  optional Weboberfläche und Teams
- Checkliste „Einrichtung abschließen“ im Hauptmenü (`e`), in der Weboberfläche und als Befehl `checklist`
- Neuer Kunde (Menü 2 → n): anlegen, vorbereiten, testen und erfassen in einem Durchgang; bei fehlenden
  Paketen für ein neues Betriebssystem wird der Repo-Sync direkt angeboten
- Checkmk-Pakete werden anhand der GPG-Signatur von Checkmk geprüft (.deb: Signatur und alle Paketteile,
  .rpm: rpmkeys); Pakete ohne gültige Signatur werden verworfen. Ersetzt die bisherige Prüfsummen-Option,
  die mangels Prüfsummen-Datei beim Hersteller nie griff bzw. mit „Pflicht“ jeden Download blockierte
- `-h` zeigt eine Kurzhilfe mit Einrichtung und Erweiterung, `--help` das Handbuch
- Handbuch: Kapitel „Später erweitern: Kunden und Master“; Skripte zum Entfernen und Zurücksetzen (`tools/`)

## 0.4.4

- Weboberfläche (optional): Übersicht, Verbindungen, Repository, Läufe mit Live-Ausgabe und Abbrechen,
  Zeitplan, Einstellungen, Hilfe, Labormodus; hell und dunkel; eigene Benutzer, HTTPS optional
- Zeitplan über einen Minuten-Timer: Änderungen in Menü oder Weboberfläche gelten sofort, ohne sudo
- Alle Kunden werden gleichzeitig aktualisiert (OS und Checkmk), der Master zuletzt; Anzahl einstellbar
- OS-Update-Bericht mit den aktualisierten Paketen, Neustart und Kernelwechsel
- Automatisches Aufräumen alter Checkmk-Versionen im Repo und auf den Systemen (`omd cleanup`), auch manuell
- Benachrichtigungen: Microsoft-Teams-Karte nach jedem Lauf, Status als Checkmk-Services (Local Check)
- Labormodus: Testsysteme auf ältere Checkmk- und OS-Stände zurücksetzen
- Vor dem Checkmk-Schritt wird erneut nach neuen Releases gesucht, falls die letzte Suche älter als 6 Stunden ist
- Repo-Sync und Wartungslauf warten aufeinander statt abzubrechen

## 0.3 und früher

- Offline-Repository je Betriebssystem (aptly, dnf-reposync), Snapshots, GPG-Signatur
- Checkmk-Patch- und Major-Updates mit Regelprüfung, Backup und automatischem Rollback
- Menü mit Einrichtungsassistent, Vorbereitungs-Skripte für Master und Kunden
