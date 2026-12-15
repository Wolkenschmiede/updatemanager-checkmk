# Änderungen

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
