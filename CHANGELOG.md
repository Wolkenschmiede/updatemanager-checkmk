# Änderungen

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
