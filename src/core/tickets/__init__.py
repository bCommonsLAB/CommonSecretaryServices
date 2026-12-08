"""
@fileoverview Tickets einer Web-Instanz (Welle T1)

@description
Geraete im Buero-Modus schicken Dateien direkt an den Secretary, ohne den
Dienst-Schluessel zu kennen. Die Web-Instanz von KnowledgeScout stellt je Auftrag
ein kurzlebiges, mit dem Dienst-Schluessel unterschriebenes Ticket aus.

- ``ticket``: Format, Signatur, Feld- und Ablaufpruefung (ohne Flask/MongoDB)
- ``config``: Einstellungen aus der Umgebung
- ``scope``:  was waehrend eines Ticket-Auftrags gilt (kein Cache, eigener Arbeitsordner)
- ``store``:  Nonces und Ticket-Jobs in MongoDB
- ``pickup``: Abholschluessel, Abholstand, Loeschen

Beschreibung fuer die Gegenseite: docs/tickets-web-instanz.md

@module core.tickets
"""
