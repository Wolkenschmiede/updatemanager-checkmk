<p align="center">
  <img src="docs/img/banner.svg" alt="updatemanager-checkmk – Offline-Updates für Checkmk-Satelliten" width="100%">
</p>

<p align="center">
  <img alt="Version" src="https://img.shields.io/badge/version-0.6.1-46C8A8">
  <img alt="Python" src="https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white">
  <img alt="Abhängigkeiten" src="https://img.shields.io/badge/abh%C3%A4ngigkeiten-keine-46C8A8">
  <img alt="Checkmk" src="https://img.shields.io/badge/Checkmk-2.x-F0B24A">
  <img alt="Lizenz" src="https://img.shields.io/badge/lizenz-MIT-blue">
</p>

<p align="center">
  <a href="#warum">Warum?</a> ·
  <a href="#funktionen">Funktionen</a> ·
  <a href="#so-funktionierts">So funktioniert’s</a> ·
  <a href="#erst-testen-dann-freigeben">Testen &amp; Freigeben</a> ·
  <a href="#weboberfläche">Weboberfläche</a> ·
  <a href="#schnellstart">Schnellstart</a> ·
  <a href="docs/HILFE.md">Handbuch</a>
</p>

---

**updatemanager-checkmk** hält verteilte Checkmk-Installationen aktuell – auch dann, wenn die Remote Sites
beim Kunden **keinen Internetzugang** haben. Ein Update-Server im NOC spiegelt die Paketquellen, lädt neue
Checkmk-Releases und spielt Betriebssystem- und Checkmk-Updates im Wartungsfenster per SSH ein:
**alle Remote Sites gleichzeitig, der Master zuletzt.** Neues wird vorher auf einer Labor-VM getestet und erst
nach der Freigabe ausgerollt. Auf den Zielsystemen wird nichts installiert.

> *English:* A self-hosted update orchestrator for distributed Checkmk setups with offline satellites.
> It mirrors OS repositories and Checkmk releases on a central server, tests new releases on lab VMs, and only
> after approval updates OS + Checkmk on all remote sites over SSH with a reverse tunnel – remote sites first,
> central site last. The UI and docs are in German.

## Warum?

Checkmk-Satelliten beim Kunden stehen oft in abgeschotteten Netzen: kein Internet, keine Freigabe nach außen,
nur ein SSH-Zugang aus dem NOC. Updates heißen dann meistens *„einloggen, Pakete per Hand kopieren, hoffen“* –
und zwar bei jedem Kunden und für jedes Patch-Release.

updatemanager-checkmk macht daraus einen automatischen, nachvollziehbaren Ablauf:

| Ohne | Mit updatemanager-checkmk |
|---|---|
| Pakete per Hand auf jede VM kopieren | eigenes Offline-Repo je Betriebssystem, erreichbar über den SSH-Tunnel |
| neue Releases ungeprüft beim Kunden | erst Repo 1 + Labortest auf einer Labor-VM, zum Kunden nur Freigegebenes aus Repo 2 |
| Reihenfolge Remote Sites → Master im Kopf behalten | fest eingebaut, Master nur wenn alle Remote Sites erfolgreich waren |
| Backup vergessen, Rollback improvisieren | Backup vor jedem Checkmk-Update, automatischer Rollback bei Fehler |
| Downtimes von Hand setzen | Downtimes über die REST-API, nach dem Update wieder entfernt |
| „Welcher Kunde hat welche Version?“ | Übersicht mit Versionen, offenen Updates und Zielversion |
| alte Checkmk-Versionen sammeln sich an | automatisches Aufräumen im Repo und auf den Systemen |

## Funktionen

- 🔌 **Offline-fähig** – Die Satelliten brauchen kein Internet und keine Freigabe nach außen. Während eines Laufs
  öffnet der Update-Server einen SSH-Reverse-Tunnel; das Repo ist auf dem Satelliten dann unter `127.0.0.1:3142` erreichbar.
- 🧭 **Erkennt alles selbst** – Betriebssystem, Version, Kernel, offene Updates, Checkmk-Version und Edition werden
  per SSH ermittelt. Kein Agent, keine Skripte, keine Zugangsdaten auf den Zielsystemen.
- 📦 **Eigenes Repository je OS** – Ubuntu, Debian, RHEL/Rocky/Alma/Oracle/CentOS Stream, SLES/openSUSE.
  Datierte Stände als Rückfallebene, GPG-signiert, ausgeliefert per nginx.
- 🚀 **Checkmk-Patch- und Major-Updates** – Neue Releases werden täglich erkannt, anhand der GPG-Signatur von Checkmk geprüft und ins Repo geladen.
- 🧪 **Repo 1 (Test) und Repo 2 (Freigabe)** – Neue Pakete landen in Repo 1; zu den Kunden kommt nur, was in Repo 2 liegt (freigegeben von Hand oder automatisch nach Labortest bzw. Wartezeit), signiert mit eigenem Freigabe-Schlüssel. Was freigegeben ist, verschwindet aus Repo 1.
- 📦 **Export und Import** – Repos als tar/tar.gz mit signiertem Manifest sichern oder auf einen anderen Update-Server übertragen; beim Import wird jede Signatur erneut geprüft.
- 🔏 **Nur signierte Pakete** – Checkmk-Pakete und rpm-Spiegel werden gegen die Herstellersignatur geprüft (Quarantäne, nicht abschaltbar), abgelehnte Dateien sofort gemeldet.
  Major-Schritte nur mit Regelprüfung (eine Version pro Schritt, vorher neuester Patch, Paket für jedes OS vorhanden, passende Edition).
- ⚡ **Parallel** – Alle Kunden werden gleichzeitig aktualisiert (einstellbar), der Master als Letztes.
- 🛟 **Sicher** – Vorprüfung (SSH, sudo, Tunnel, Uhrzeit, Site), `omd update` ohne `-f`, Backup und automatischer Rollback.
- 🗓️ **Zeitplan** – Repo-Sync täglich, Wartungsfenster frei wählbar. Änderungen gelten sofort, ohne sudo.
- 🖥️ **Weboberfläche** – optional, zum Ein- und Ausschalten: Übersicht mit „Wartet auf dich“, Freigaben (beide Repos untereinander, Freigeben per Klick, Labor, Upload, Export, Regeln), Systeme, Läufe live, Zeitplan, Einstellungen, Hilfe.
- 🧭 **Leicht zu bedienen** – Terminal-Menü nach Aufgaben geordnet, oben immer „Wartet auf dich“ mit dem Menü, in dem es weitergeht; Voreinstellungen für die Freigabe-Regeln; `?` erklärt jedes Menü.
- 🔔 **Benachrichtigungen** – Microsoft-Teams-Karte nach jedem Lauf (mit Paketliste), sofort bei neuen Ständen, Labortest-Ergebnissen, wartenden Freigaben und neuen OS-Major-Versionen; Status als Checkmk-Services.
- 🧹 **Aufräumen** – nicht mehr benötigte Checkmk-Pakete im Repo und auf den Systemen (`omd cleanup`) werden entfernt.
- 🔬 **Labortest** – Neue Stände werden nach dem Sync automatisch auf Labor-Systemen eingespielt und technisch
  geprüft (Dienste, Version, Weboberfläche, Rollback bei Fehler). Die Version bleibt im Labor installiert – für die
  eigene Prüfung vor der Freigabe.
- ⬆️ **OS-Upgrades** – Neue Major-Version des Betriebssystems (z. B. Ubuntu 24.04 → 26.04) wie bei Checkmk: das
  neue OS wird gespiegelt, auf einer Labor-VM mit dem alten OS getestet, von dir für ausgewählte Systeme freigegeben
  und im Wartungsfenster nacheinander eingespielt, der Master zuletzt. Mehrere Labor-VMs mit verschiedenen
  Betriebssystemen möglich. Wege: apt (Ubuntu, Debian), Leapp (RHEL, Oracle, AlmaLinux, CentOS Stream), zypper (Leap).
- 🧪 **Labormodus** – setzt Testsysteme auf ältere Checkmk- und OS-Stände zurück, um den kompletten Ablauf zu üben.
- 🐍 **Ohne Abhängigkeiten** – Python 3, nur Standardbibliothek. Menü mit Einrichtungsassistent, alles auch als CLI-Befehl.

## So funktioniert’s

<p align="center">
  <img src="docs/img/architektur.svg" alt="Architektur: Update-Server im NOC mit Repo 1 und Repo 2, Labor-VM für den Labortest, Satelliten beim Kunden über SSH-Reverse-Tunnel" width="100%">
</p>

Der **Update-Server** (eine Linux-VM im NOC) vereint Repositories und Steuerung. Er baut jede Verbindung selbst auf –
die Kunden-VMs verbinden sich nie ins NOC. Pakete laufen ausschließlich durch den Tunnel in dieser SSH-Verbindung.
Ohne Lauf kein Tunnel, ohne Tunnel keine Pakete: Updates kommen nur aus dem gesteuerten Ablauf.

- **Repo 1 (Test)** – hier landet alles Neue aus dem täglichen Repo-Sync, nur mit gültiger Herstellersignatur.
- **Labor-VM** – eine eigene VM im NOC, aufgebaut wie ein Kunde. Sie bekommt Repo 1 und Repo 2 über den Tunnel;
  der Update-Server spielt Neues per SSH ein und prüft es technisch (Labortest). Die getestete Version bleibt dort
  installiert, damit du selbst prüfen kannst. Die Labor-VM gibt nichts an den Update-Server zurück.
- **Repo 2 (Freigabe)** – bei der Freigabe übernimmt der Update-Server seine geprüfte Originaldatei hierher
  (gleiche SHA256 wie im Labortest). Nur diesem Repo und seinem Schlüssel vertrauen Kunden und Master.
- **Kunden und Master** holen im Wartungsfenster über den Tunnel ausschließlich aus Repo 2 – erst alle Remote Sites
  gleichzeitig, zuletzt der Master.

### Vom Release zum Kunden

<p align="center">
  <img src="docs/img/ablauf-kurz.svg" alt="Ablauf: Repo-Sync, Repo 1, Labortest, Freigabe, Repo 2, dann im Wartungsfenster Vorprüfung, OS-Update, Remote Sites, Master, Aufräumen" width="100%">
</p>

<details>
<summary><b>Detaillierter Ablauf (OS-Update und Checkmk-Update)</b></summary>
<br>
<p align="center">
  <img src="docs/img/ablauf.svg" alt="Detaillierte Abläufe für OS-Update und Checkmk-Update" width="100%">
</p>
</details>

### Entscheidungen pro Site

| Situation | Aktion |
|---|---|
| Site auf Zielversion (neueste Version in Repo 2) | nichts |
| neue Version nur in Repo 1, noch nicht freigegeben | nichts – erst nach der Freigabe |
| Site älter, gleiche Major-Version | Remote Site aktualisieren |
| alle Remote Sites erfolgreich, Master älter | Master aktualisieren |
| mindestens eine Remote Site nicht erfolgreich | Master bleibt, Bericht |
| neue Major-Version, alle Regeln erfüllt | Major-Schritt: erst Remote Sites, dann Master |
| neue Major-Version, Regel verletzt | blockiert, Meldung (z. B. „OS-Upgrade nötig“) |
| neue OS-Major-Version, Upgrade freigegeben | OS-Upgrade nach den Updates, ein System nach dem anderen, Master zuletzt |
| Edition weicht ab | blockiert, Meldung |
| Vorprüfung fehlgeschlagen | überspringen, Bericht |

## Erst testen, dann freigeben

<p align="center">
  <img src="docs/img/freigabe.svg" alt="Freigabe-Ablauf: Repo-Sync, Repo 1, Labortest, Freigabe, Repo 2, Wartungsfenster" width="100%">
</p>

| | Repo 1 · Test | Repo 2 · Freigabe |
|---|---|---|
| Inhalt | nur Neues, noch nicht Freigegebenes | alle freigegebenen Checkmk-Versionen und OS-Stände |
| bekommen | Labor-VMs und Systeme im Kanal „auch Ungetestetes“ | alle Kunden und der Master |
| signiert mit | Test-Schlüssel | Freigabe-Schlüssel – nur dem vertrauen die Kunden |

- **Labortest:** Direkt nach dem Repo-Sync spielt der Update-Server das Neue auf den Labor-VMs ein – genau wie im
  Wartungsfenster, ab dem im Labor installierten Stand – und prüft danach technisch Dienste, Version und
  Weboberfläche. Schlägt das fehl, geht das Labor zurück auf den vorherigen Stand; sonst bleibt die neue Version
  installiert, damit du selbst prüfen kannst – bis eine neuere Version kommt. Zurücksetzen von Hand (Checkmk-Site
  oder OS-Stand, fehlende Versionen werden dafür in Repo 1 bereitgestellt): Menü `f → r`.
- **Freigabe:** von Hand (Menü `f`, Weboberfläche, `updatemanager-checkmk release …`) oder automatisch nach Regeln,
  z. B. „Betriebssysteme nach bestandenem Labortest + 1 Tag Wartezeit, Checkmk nur von Hand“. Freigegeben wird genau
  die getestete Datei (SHA256), mit signiertem Protokoll. Danach verschwindet sie aus Repo 1.
- **Zurückziehen** setzt Repo 2 auf den vorherigen Stand zurück.
- **OS-Upgrades** (neue Major-Version des Betriebssystems) laufen genauso – Labortest auf einer Labor-VM mit dem alten
  OS, Freigabe immer von Hand und für ausgewählte Systeme (Menü `f → u`, Weboberfläche *Freigaben → OS-Upgrades*).
  Vor jedem Eingriff ein Probelauf; scheitert er, bleibt das System unverändert. Ein OS-Upgrade lässt sich nicht
  zurückdrehen – vorher Snapshot der VM.

## Weboberfläche

Die Weboberfläche ist optional (`updatemanager-checkmk web on`), läuft standardmäßig nur auf `127.0.0.1:8470`
und wird per SSH-Tunnel geöffnet. Sie kann alles, was das Terminal-Menü kann – mit Live-Ausgabe der Läufe.
Hell und dunkel, mit eigenen Benutzern.

<p align="center">
  <img src="docs/img/screen-dashboard-dark.png" alt="Übersicht: Wartet auf dich, Master oben, Kunden darunter, Versionen und offene Updates" width="100%">
</p>

<table>
  <tr>
    <td width="50%"><img src="docs/img/screen-freigaben-dark.png" alt="Freigaben: Repo 1 und Repo 2 untereinander"><br><sub><b>Freigaben</b> – Repo 1 und Repo 2 untereinander, Labortest, Freigeben per Klick</sub></td>
    <td width="50%"><img src="docs/img/screen-systeme-dark.png" alt="Systeme: Master, Kunden und Labor-Systeme"><br><sub><b>Systeme</b> – Master, Kunden und Labor-Systeme in einer Liste</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/img/screen-regeln-light.png" alt="Regeln für die Freigabe mit Voreinstellungen"><br><sub><b>Regeln</b> – Voreinstellungen oder jede Regel einzeln</sub></td>
    <td width="50%"><img src="docs/img/screen-zeitplan-light.png" alt="Zeitplan"><br><sub><b>Zeitplan</b> – Wartungsfenster und Repo-Sync, gilt sofort</sub></td>
  </tr>
</table>

<details>
<summary><b>Weitere Ansichten: Hell-Modus, System, Labor, Anmeldung</b></summary>
<br>
<img src="docs/img/screen-dashboard-light.png" alt="Übersicht im hellen Modus" width="100%">
<img src="docs/img/screen-system-dark.png" alt="Detailansicht eines Kunden" width="100%">
<img src="docs/img/screen-labor-dark.png" alt="Labor-Systeme und letzte Labortests" width="100%">
<img src="docs/img/screen-login-dark.png" alt="Anmeldung" width="100%">
</details>

> Die Screenshots stammen aus einer Testumgebung mit erfundenen Systemen und Adressen aus den Dokumentationsnetzen.

**Im Terminal** ist das Menü nach denselben Aufgaben geordnet – oben steht immer, was auf dich wartet:

```
  Wartet auf dich:
    ▲ Rocky Linux 9 – Stand 15.12.2026 05:32 prüfen und freigeben  → Menü f
  Nächstes Wartungsfenster: Mo 21.12. 09:00–12:00 · 1 System(e) mit OS-Updates

  1) Übersicht       Systeme, Repos, was als Nächstes passiert
  f) Freigaben       Repo 1 (Test) → Repo 2 (Freigabe)
  2) Systeme         Kunden, Master und Labor-Systeme
  3) Updates jetzt   Vorprüfung, OS-/Checkmk-Update, Wartungslauf
  4) Zeitplan        Wartungsfenster und täglicher Repo-Sync
  5) Einstellungen   Repository, SSH, Benachrichtigungen, Weboberfläche, Update-Server
  6) Logs            Protokolle aller Läufe
```

## Schnellstart

**Voraussetzungen**

- Update-Server: Ubuntu Server (getestet mit 24.04), Python 3, Internetzugang für Paketquellen und Checkmk-Download
- Master und Satelliten: ein von Checkmk unterstütztes Linux, erreichbar per SSH vom Update-Server
- Checkmk 2.x – Community oder kommerzielle Edition (für kommerzielle Editionen: Download-Zugang zum Kundenportal)
- Ein Automationsbenutzer auf dem Master (REST-API, Recht auf Downtimes)

**Vorher bereitlegen:** IP und Site-Name des Masters, einen Automation-User mit Secret im Master,
je Kunden-VM die IP, den Namen der Remote Site und einen Admin-Login mit sudo.

**Installation und Einrichtung – in einem Durchgang**

```bash
git clone https://github.com/Wolkenschmiede/updatemanager-checkmk.git
cd updatemanager-checkmk
./install.sh                     # installiert nach /opt/updatemanager-checkmk
updatemanager-checkmk            # Einrichtungsassistent
```

Der Assistent fragt die Einstellungen ab und erledigt danach alles, damit die Updates sofort automatisch laufen:

1. Update-Server einrichten (aptly, nginx, Repo-Schlüssel, optional Zeitquelle)
2. REST-API des Masters prüfen
3. Master und Kunden vorbereiten – per Admin-Login der jeweiligen VM
4. Repo synchronisieren
5. Verbindung zu allen Systemen testen
6. Zeitplan aktivieren – optional Weboberfläche und Teams

Jeder Schritt lässt sich überspringen. Was offen ist, zeigt die **Checkliste** im Menü (`e`), in der Weboberfläche
und per `updatemanager-checkmk checklist`.

**Später erweitern**

| Aufgabe | Menü |
|---|---|
| Was wartet auf mich? | Hauptmenü oben · `updatemanager-checkmk todo` |
| Alles neu prüfen und einlesen | `a` · `updatemanager-checkmk refresh` |
| Freigeben, Labortest, Regeln | `f` |
| OS-Upgrade (neue Major-Version) testen und freigeben | `f → u` |
| Neuen Kunden anbinden (anlegen, vorbereiten, testen) | `2 → n` |
| Labor-System anlegen | `2 → l` |
| Master ändern | `2 → Master → 1` |
| Was fehlt noch? | `e` |

**Auf eine neue Version aktualisieren** – Einstellungen, Logs, Zustand und Repo bleiben erhalten:

```bash
cd updatemanager-checkmk && git pull && ./install.sh
```

Ohne Git: das ZIP von GitHub herunterladen, entpacken und darin `bash install.sh` ausführen. Was sich geändert hat,
steht im [CHANGELOG](CHANGELOG.md).

Alle Befehle: `updatemanager-checkmk -h` · Handbuch: `updatemanager-checkmk --help` bzw. [docs/HILFE.md](docs/HILFE.md).

## Sicherheit

- Der Update-Server darf auf allen Satelliten Pakete installieren – er ist damit ein **hochprivilegiertes System**
  und gehört entsprechend geschützt.
- Der Service-Benutzer auf den Zielsystemen meldet sich nur per Schlüssel an und hat sudo ausschließlich für
  Paketverwaltung, `omd` und `reboot`.
- Geheimnisse (Download-Zugang, REST-API-Secret, Teams-Webhook) liegen nur im Secrets-Verzeichnis des
  Update-Servers (Rechte 600) – nie in `conf/` und nie im Git.
- Die Weboberfläche lauscht standardmäßig nur lokal, nutzt gehashte Passwörter (PBKDF2), HttpOnly-/SameSite-Cookies,
  CSRF-Schutz und eine strikte Content-Security-Policy. HTTPS ist optional (`web tls`).

Sicherheitslücke gefunden? Siehe [SECURITY.md](SECURITY.md).

## Stand und Grenzen

- Im Labor durchgespielt: Ubuntu 24.04, Checkmk 2.5 Community – Repo-Sync, OS- und Patch-Updates im Zeitplan, Labormodus, Teams.
- Repo 1/Repo 2 mit Labortest und Freigaben ist neu (0.5.x): mit Tests gegen echtes aptly/createrepo_c abgedeckt,
  die Labor-VM läuft im Testaufbau – Erfahrungen aus dem Betrieb folgen.
- Debian, die EL-Familie und SUSE sind eingebaut, aber noch nicht an echten Systemen geprüft.
- OS-Upgrades (0.6.0): nur der Ubuntu-Weg ist im Labor erprobt; Debian, Leapp und openSUSE Leap sind eingebaut, aber
  ungetestet. Rocky Linux und SLES 15 → 16 nur von Hand (kein Weg über den Tunnel).
- Download-Pfade für kommerzielle Editionen sind noch nicht mit echten Zugangsdaten geprüft.
- E-Mail-Benachrichtigung ist nicht eingebaut (Teams und Checkmk-Services schon).

Rückmeldungen aus anderen Umgebungen sind sehr willkommen – gern als Issue.

## Dokumentation

| Dokument | Inhalt |
|---|---|
| [docs/HILFE.md](docs/HILFE.md) | Handbuch: Einrichtung, Master und Kunden vorbereiten, Befehle, Weboberfläche, Fehlerbehebung |
| [docs/PROGRAMMBESCHREIBUNG.md](docs/PROGRAMMBESCHREIBUNG.md) | Konzept: Grundprinzipien, Architektur, Abläufe, Rechte |
| [tools/](tools/) | Skripte zum Entfernen und vollständigen Zurücksetzen (siehe Handbuch) |
| [CHANGELOG.md](CHANGELOG.md) | Änderungen je Version |

## Lizenz und Hinweise

Veröffentlicht unter der [MIT-Lizenz](LICENSE). Die mitgelieferten Schriften IBM Plex stehen unter der
[SIL Open Font License](umc/web/fonts/OFL.txt).

Dies ist ein unabhängiges Community-Projekt und steht in keiner Verbindung zur Checkmk GmbH.
„Checkmk“ ist eine Marke der Checkmk GmbH. Updates verändern produktive Systeme – bitte zuerst in einer
Testumgebung ausprobieren (dafür gibt es den Labormodus).
