#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
copia_video.py — Userbot personale (Telethon) per copiare tutti i video
da un gruppo/canale Telegram dentro un tuo gruppo, anche 24/7 su GitHub Actions.

Come funziona:
  - Si collega al tuo account Telegram (Telethon), cosi puo leggere anche i video
    gia presenti nello storico del 1° gruppo (dove non sei admin e non puoi mettere bot).
  - Copia ogni video pulito nel tuo 2° gruppo (senza scritta "Inoltrato da"),
    senza duplicati e salvando i progressi su copia_video_stato.json.
  - Su GitHub Actions lavora a turni automatici continui senza tenere il telefono acceso.

Passaggio 1 (una sola volta, su Google Colab o PC):
  python copia_video.py --genera-sessione
  -> Stampa la stringa TG_SESSION e gli ID dei tuoi gruppi da mettere nei GitHub Secrets.

Passaggio 2 (su GitHub Actions con copia_video.yml):
  Imposta i Secrets: TG_API_ID, TG_API_HASH, TG_SESSION, TG_DA, TG_A
"""

from __future__ import annotations

import argparse
import asyncio
import binascii
from html import escape as html_escape
import json
import os
import re
import sys
import time

try:
    from telethon import TelegramClient, events
    from telethon.errors import (
        ChatAdminRequiredError,
        ChatForwardsRestrictedError,
        ChatWriteForbiddenError,
        FileReferenceExpiredError,
        FloodWaitError,
    )
    from telethon.sessions import StringSession

    HAS_TELETHON = True
except ImportError:
    TelegramClient = None
    events = None
    StringSession = None
    FloodWaitError = Exception
    ChatAdminRequiredError = Exception
    ChatForwardsRestrictedError = Exception
    ChatWriteForbiddenError = Exception
    FileReferenceExpiredError = Exception
    HAS_TELETHON = False


STATO_FILE_DEFAULT = "copia_video_stato.json"
PAUSA_INVIO_DEFAULT = 2.5


def e_video_copiabile(msg, includi_gif: bool = False) -> bool:
    """True se il messaggio contiene un video (video normale, videomessaggio o file video)."""
    if msg is None or getattr(msg, "action", None) is not None:
        return False
    if getattr(msg, "video", None) is not None:
        return True
    if getattr(msg, "video_note", None) is not None:
        return True
    if includi_gif and getattr(msg, "gif", None) is not None:
        return True
    doc = getattr(msg, "document", None)
    if doc is not None:
        mime = (getattr(doc, "mime_type", None) or "").lower()
        attrs = getattr(doc, "attributes", None) or []
        is_anim = any(type(a).__name__ == "DocumentAttributeAnimated" for a in attrs)
        if mime.startswith("video/"):
            if is_anim and not includi_gif:
                return False
            return True
        for attr in attrs:
            if type(attr).__name__ == "DocumentAttributeFilename":
                fname = (getattr(attr, "file_name", None) or "").lower()
                if fname.endswith((".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v")):
                    return True
    return False


def chiavi_video(msg) -> list[str]:
    """Chiavi per non ricopiare due volte lo stesso video in caso di ripresa o doppioni."""
    chiavi = []
    doc = getattr(msg, "document", None) or getattr(msg, "video", None)
    if doc is not None:
        doc_id = getattr(doc, "id", None)
        if doc_id:
            chiavi.append("doc:{}".format(doc_id))
        size = int(getattr(doc, "size", 0) or 0)
        dur = 0
        for attr in getattr(doc, "attributes", None) or []:
            if type(attr).__name__ == "DocumentAttributeVideo":
                dur = int(getattr(attr, "duration", 0) or 0)
                break
        if size > 0 and dur > 0:
            chiavi.append("sd:{}|{}".format(size, dur))
    chiavi.append("msg:{}".format(getattr(msg, "id", 0)))
    return chiavi


def carica_stato(percorso: str) -> dict:
    if os.path.exists(percorso):
        try:
            with open(percorso, encoding="utf-8") as f:
                dati = json.load(f)
            if isinstance(dati, dict):
                dati.setdefault("copiati", {})
                dati.setdefault("ultimo_id", {})
                return dati
        except (OSError, json.JSONDecodeError):
            pass
    return {"copiati": {}, "ultimo_id": {}}


def salva_stato(percorso: str, stato: dict) -> None:
    tmp = percorso + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(stato, f, ensure_ascii=False, indent=1)
    os.replace(tmp, percorso)


def chiave_coppia(src_id, dst_id) -> str:
    return "{}->{}".format(src_id, dst_id)


def video_gia_copiato(msg, set_copiati: set[str]) -> bool:
    return any(k in set_copiati for k in chiavi_video(msg))


def segna_video_copiato(msg, set_copiati: set[str]) -> None:
    for k in chiavi_video(msg):
        set_copiati.add(k)


def env_bool(nome: str, default: bool = False) -> bool:
    val = (os.environ.get(nome) or "").strip().lower()
    if not val:
        return default
    return val not in ("0", "false", "no", "n", "off")


def pulisci_sessione(raw: str) -> str:
    """Pulisce TG_SESSION da cornici/spazi/a-capo/prefissi accidentali e ripristina eventuale padding '=' finale."""
    s = (raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"=+\s*COPIA\s+QUESTA\s+STRINGA[^\n=]*=+", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"={3,}", " ", s)
    s = re.sub(r"\s+", "", s)
    if s.startswith("TG_SESSION="):
        s = s[len("TG_SESSION="):]
    s = s.strip("\"'`")
    if s.startswith("1") and len(s) >= 2:
        payload = s[1:]
        rem = len(payload) % 4
        if rem in (2, 3) and "=" not in payload:
            s = s + ("=" * (4 - rem))
    return s


def crea_sessione_da_stringa(raw: str):
    pulita = pulisci_sessione(raw)
    if not pulita:
        return None
    if StringSession is None:
        return None
    try:
        return StringSession(pulita)
    except (binascii.Error, ValueError, TypeError, Exception) as exc:
        raise RuntimeError(
            "TG_SESSION non valida o tagliata durante il copia-incolla "
            "(ricevuti {} caratteri, di solito sono 353; errore: {}). "
            "Rigenerala con copia_video.ipynb su Colab: ora te la manda nei Messaggi Salvati di Telegram per copiarla con un tocco."
            .format(len(pulita), exc)
        )


def chiedi_credenziali(args, richiedi_sessione_se_non_interattivo: bool = False) -> tuple[int, str, str, str]:
    api_id_raw = str(args.api_id or os.environ.get("TG_API_ID") or "").strip()
    api_hash = str(args.api_hash or os.environ.get("TG_API_HASH") or "").strip()
    phone = str(args.telefono or os.environ.get("TG_PHONE") or "").strip()
    session_str = pulisci_sessione(str(args.sessione or os.environ.get("TG_SESSION") or ""))

    if not api_id_raw:
        if not sys.stdin.isatty():
            raise RuntimeError("Manca TG_API_ID nei Secrets di GitHub.")
        print("\nOttieni API ID e API HASH gratis su https://my.telegram.org -> API development tools")
        api_id_raw = input("Inserisci API ID: ").strip()
    if not api_id_raw.isdigit():
        raise ValueError("API ID non valido: deve essere un numero intero.")

    if not api_hash:
        if not sys.stdin.isatty():
            raise RuntimeError("Manca TG_API_HASH nei Secrets di GitHub.")
        api_hash = input("Inserisci API HASH: ").strip()
    if not api_hash:
        raise ValueError("API HASH mancante.")

    if richiedi_sessione_se_non_interattivo and not session_str and not sys.stdin.isatty():
        raise RuntimeError(
            "Manca TG_SESSION nei Secrets di GitHub. Generala una volta con copia_video.ipynb su Colab."
        )

    return int(api_id_raw), api_hash, phone, session_str


def _match_dialog(dialog, target: str) -> bool:
    t = target.strip()
    tl = t.lower()
    ent = dialog.entity
    eid = getattr(ent, "id", None)
    did = getattr(dialog, "id", None)
    if t.lstrip("-").isdigit():
        cand = {str(did), str(eid)}
        if eid is not None:
            cand.add("-100{}".format(eid))
            cand.add("-{}".format(eid))
        return t in cand
    uname = (getattr(ent, "username", None) or "").lower()
    if uname and (tl.lstrip("@") == uname or "t.me/{}".format(uname) in tl):
        return True
    return tl in (dialog.title or "").lower()


async def scegli_chat(client, target: str | None, prompt: str, escludi_id=None):
    dialoghi = []
    async for d in client.iter_dialogs():
        if d.is_group or d.is_channel:
            dialoghi.append(d)

    if target:
        for d in dialoghi:
            if _match_dialog(d, target):
                return d.entity
        t = target.strip()
        if t.startswith("@") or "t.me/" in t:
            return await client.get_entity(t)
        raise ValueError("Chat '{}' non trovata tra i tuoi gruppi/canali.".format(target))

    if not sys.stdin.isatty():
        raise RuntimeError("Manca TG_DA o TG_A nei Secrets/variabili di GitHub.")

    lista = [d for d in dialoghi if escludi_id is None or getattr(d.entity, "id", None) != escludi_id]
    if not lista:
        raise RuntimeError("Nessun gruppo o canale trovato su questo account.")

    print("\n" + prompt)
    for idx, d in enumerate(lista, start=1):
        tipo = "Gruppo" if d.is_group else "Canale"
        print("  [{}] {} ({} · ID: {})".format(idx, d.title, tipo, d.id))

    scelta = input("\nInserisci il numero scelto: ").strip()
    if not scelta.isdigit() or not (1 <= int(scelta) <= len(lista)):
        raise ValueError("Scelta non valida.")
    return lista[int(scelta) - 1].entity


async def invia_video_sicuro(client, src_entity, dst_entity, msg, con_didascalia: bool, scadenza: float | None) -> str:
    """
    Invia un singolo video nel gruppo di destinazione gestendo FloodWait e file_reference scaduto.
    Ritorna: 'ok', 'skip', o 'stop' (tempo turno finito durante FloodWait).
    """
    messaggio_corrente = msg
    for _ in (1, 2, 3):
        try:
            didascalia = (getattr(messaggio_corrente, "message", None) or "") if con_didascalia else ""
            await client.send_file(dst_entity, messaggio_corrente.media, caption=didascalia)
            return "ok"
        except FileReferenceExpiredError:
            aggiornato = await client.get_messages(src_entity, ids=messaggio_corrente.id)
            if not aggiornato or not getattr(aggiornato, "media", None):
                return "skip"
            messaggio_corrente = aggiornato
        except FloodWaitError as e:
            attesa = int(getattr(e, "seconds", 20)) + 2
            if scadenza is not None and (time.monotonic() + attesa >= scadenza):
                print("  FloodWait di {} s oltre fine turno: salvo e continuo al prossimo turno.".format(attesa))
                return "stop"
            print("  Telegram chiede pausa di {} secondi (FloodWait)... attendo.".format(attesa))
            await asyncio.sleep(attesa)
        except ChatForwardsRestrictedError:
            raise RuntimeError(
                "Il gruppo di origine ha il blocco salvataggio/inoltro attivato dagli admin (contenuto protetto)."
            )
        except (ChatWriteForbiddenError, ChatAdminRequiredError) as e:
            raise RuntimeError(
                "Non hai il permesso di inviare video nel gruppo di destinazione ({}).".format(e)
            )
    return "skip"


CLIENT_INFO = {
    "device_model": "CopiaVideo",
    "system_version": "Linux",
    "app_version": "2.0",
}


async def genera_sessione(args) -> int:
    api_id, api_hash, phone, _ = chiedi_credenziali(args, richiedi_sessione_se_non_interattivo=False)
    client = TelegramClient(StringSession(), api_id, api_hash, **CLIENT_INFO)
    await client.start(phone=phone or None)
    try:
        me = await client.get_me()
        sessione_str = client.session.save()
        print("\nConnesso come: {} (@{})".format(me.first_name or "", me.username or me.id))
        print("\n=== COPIA QUESTA STRINGA NEL SECRET 'TG_SESSION' SU GITHUB ===")
        print(sessione_str)
        print("==============================================================\n")
        print("Elenco dei tuoi gruppi e canali (usa l'ID per TG_DA e TG_A):")
        gruppi = []
        async for d in client.iter_dialogs():
            if d.is_group or d.is_channel:
                tipo = "Gruppo" if d.is_group else "Canale"
                gruppi.append((d.title or "", d.id, tipo))
                print("  • {}  ->  ID: {}  ({})".format(d.title, d.id, tipo))

        try:
            await client.send_message(
                "me",
                "<b>Chiave TG_SESSION per GitHub</b> (tocca il codice qui sotto per copiarlo intero senza errori):\n\n"
                "<code>{}</code>".format(html_escape(sessione_str)),
                parse_mode="html",
            )
            if gruppi:
                righe = ["<b>ID dei tuoi gruppi/canali (per TG_DA e TG_A):</b>"]
                for titolo, did, tipo in gruppi[:45]:
                    righe.append("• {} ({}): <code>{}</code>".format(html_escape(titolo), html_escape(tipo), did))
                await client.send_message("me", "\n".join(righe), parse_mode="html")
            print("\n✅ Ho inviato TG_SESSION e gli ID anche nei tuoi 'Messaggi Salvati' su Telegram:")
            print("   apri Telegram -> Messaggi Salvati -> tocca la stringa per copiarla con un clic!")
        except Exception as exc:
            print("\nNota: non sono riuscito a mandare il riepilogo nei Messaggi Salvati ({}).".format(exc))
        return 0
    finally:
        await client.disconnect()


async def esegui(args) -> int:
    if args.genera_sessione:
        return await genera_sessione(args)

    api_id, api_hash, phone, session_str = chiedi_credenziali(args, richiedi_sessione_se_non_interattivo=True)
    sessione = crea_sessione_da_stringa(session_str) if session_str else "copia_video_account"
    client = TelegramClient(sessione, api_id, api_hash, **CLIENT_INFO)
    scadenza = (time.monotonic() + args.secondi_max) if args.secondi_max > 0 else None

    try:
        if session_str or not sys.stdin.isatty():
            await client.connect()
            auth_err = ""
            try:
                me = await client.get_me()
            except Exception as exc:
                me = None
                auth_err = str(exc)
            if me is None:
                dettaglio = " ({})".format(auth_err) if auth_err else ""
                raise RuntimeError(
                    "Telegram ha scollegato o rifiutato la sessione TG_SESSION{}. "
                    "Controlla su Telegram -> Impostazioni -> Dispositivi che la sessione non sia stata chiusa/bloccata, "
                    "poi rigenera TG_SESSION con copia_video.ipynb su Colab, aggiorna il Secret TG_SESSION su GitHub e rilancia."
                    .format(dettaglio)
                )
        else:
            await client.start(phone=phone or None)
            me = await client.get_me()
        print("\nConnesso come: {} (@{})".format(me.first_name or "", me.username or me.id))

        src_entity = await scegli_chat(
            client,
            args.da,
            "1) Scegli il gruppo/canale DA CUI prendere i video:",
        )
        dst_entity = await scegli_chat(
            client,
            args.a,
            "2) Scegli il TUO gruppo IN CUI inviare i video:",
            escludi_id=getattr(src_entity, "id", None),
        )

        src_titolo = getattr(src_entity, "title", str(src_entity))
        dst_titolo = getattr(dst_entity, "title", str(dst_entity))
        coppia = chiave_coppia(getattr(src_entity, "id", src_titolo), getattr(dst_entity, "id", dst_titolo))

        stato = carica_stato(args.stato)
        set_copiati = set(stato["copiati"].get(coppia) or [])
        ultimo_id_visto = int((stato.get("ultimo_id") or {}).get(coppia) or 0)

        def _salva_progresso() -> None:
            stato["copiati"][coppia] = sorted(set_copiati)[-50000:]
            stato.setdefault("ultimo_id", {})[coppia] = ultimo_id_visto
            salva_stato(args.stato, stato)

        print("\nModalita: {} | '{}' -> '{}' (da msg > {})".format(
            "solo nuovi da ora" if args.solo_nuovi else "storico + nuovi",
            src_titolo, dst_titolo, ultimo_id_visto,
        ))
        id_video: list[int] = []
        saltati_gia_copiati = 0
        letti = 0
        nuovo_max_id = ultimo_id_visto
        interrotto_tempo = False

        if args.solo_nuovi and ultimo_id_visto == 0:
            ultimi = await client.get_messages(src_entity, limit=1)
            ultimo_id_visto = ultimi[0].id if ultimi else 1
            nuovo_max_id = ultimo_id_visto
            _salva_progresso()
            print("Storico saltato: parto dai nuovi video dopo il messaggio {}.".format(ultimo_id_visto))
        else:
            iter_kwargs = {"limit": args.limite or None, "reverse": True}
            if ultimo_id_visto > 0:
                iter_kwargs["min_id"] = ultimo_id_visto

            async for msg in client.iter_messages(src_entity, **iter_kwargs):
                letti += 1
                if msg.id > nuovo_max_id:
                    nuovo_max_id = msg.id
                if not e_video_copiabile(msg, includi_gif=args.includi_gif):
                    continue
                if video_gia_copiato(msg, set_copiati):
                    saltati_gia_copiati += 1
                    continue
                id_video.append(msg.id)
                if len(id_video) % 100 == 0:
                    print("  trovati {} nuovi video da copiare (letti {} msg)...".format(len(id_video), letti))

            if not args.solo_nuovi or id_video:
                print("\n--- RIEPILOGO ---")
                print("Da:                 {}".format(src_titolo))
                print("A (tuo gruppo):     {}".format(dst_titolo))
                print("Messaggi letti:     {}".format(letti))
                print("Gia copiati prima:  {}".format(saltati_gia_copiati))
                print("Video da inviare:   {}".format(len(id_video)))
                print("-----------------")

            if args.simula:
                print("\nModalita --simula attiva: nessun video e stato inviato.")
                return 0

            if id_video and not args.si and not args.solo_nuovi and sys.stdin.isatty():
                conf = input("\nConfermi l'invio di {} video in '{}'? Scrivi SI: ".format(len(id_video), dst_titolo)).strip()
                if conf != "SI":
                    print("Operazione annullata. Nessun video inviato.")
                    return 0

            inviati = 0
            errori = 0
            totale = len(id_video)
            for idx in range(0, totale, 50):
                if scadenza is not None and time.monotonic() >= scadenza:
                    interrotto_tempo = True
                    break
                blocco_ids = id_video[idx:idx + 50]
                messaggi = await client.get_messages(src_entity, ids=blocco_ids)
                if not isinstance(messaggi, list):
                    messaggi = [messaggi]
                for msg in messaggi:
                    if scadenza is not None and time.monotonic() >= scadenza:
                        interrotto_tempo = True
                        break
                    if not msg or not e_video_copiabile(msg, includi_gif=args.includi_gif):
                        continue
                    if msg.id > ultimo_id_visto:
                        ultimo_id_visto = msg.id
                    if video_gia_copiato(msg, set_copiati):
                        continue
                    esito = await invia_video_sicuro(
                        client, src_entity, dst_entity, msg, args.con_didascalia, scadenza
                    )
                    if esito == "stop":
                        interrotto_tempo = True
                        break
                    if esito == "ok":
                        segna_video_copiato(msg, set_copiati)
                        inviati += 1
                        if inviati % 10 == 0 or inviati == totale:
                            _salva_progresso()
                        print("Inviati {}/{}...".format(inviati, totale))
                        await asyncio.sleep(args.pausa)
                    else:
                        errori += 1
                _salva_progresso()
                if interrotto_tempo:
                    break

            if not interrotto_tempo and nuovo_max_id > ultimo_id_visto:
                ultimo_id_visto = nuovo_max_id
            _salva_progresso()

            if interrotto_tempo:
                print("\nFine turno ({} inviati finora): stato salvato, il prossimo turno riprende da qui."
                      .format(inviati))
                return 0

            print("\nCopia storico completata: {} video inviati in '{}' ({} saltati/errori)."
                  .format(inviati, dst_titolo, errori))

        if args.anche_nuovi or args.solo_nuovi:
            if args.simula:
                print("Modalita --simula: salto ascolto live.")
                return 0
            print("\nIn ascolto per nuovi video in '{}'...".format(src_titolo))

            @client.on(events.NewMessage(chats=src_entity))
            async def on_nuovo_messaggio(evento):
                nonlocal ultimo_id_visto
                msg = evento.message
                if msg and msg.id > ultimo_id_visto:
                    ultimo_id_visto = msg.id
                if not e_video_copiabile(msg, includi_gif=args.includi_gif):
                    return
                if video_gia_copiato(msg, set_copiati):
                    return
                try:
                    esito = await invia_video_sicuro(
                        client, src_entity, dst_entity, msg, args.con_didascalia, scadenza
                    )
                    if esito == "ok":
                        segna_video_copiato(msg, set_copiati)
                        _salva_progresso()
                        print("Nuovo video copiato (msg {}) -> '{}'.".format(msg.id, dst_titolo))
                except Exception as exc:
                    print("Errore copia live msg {}: {}".format(msg.id, exc))

            if scadenza is not None:
                rimasto = scadenza - time.monotonic()
                while rimasto > 0 and client.is_connected():
                    await asyncio.sleep(min(15.0, rimasto))
                    rimasto = scadenza - time.monotonic()
                _salva_progresso()
                print("Turno di ascolto completato, stato salvato.")
            else:
                await client.run_until_disconnected()

        return 0
    finally:
        await client.disconnect()


def main(argv: list[str]) -> int:
    if not HAS_TELETHON:
        print("Manca la libreria 'telethon'.")
        print("Installala prima con: pip install telethon")
        return 1

    p = argparse.ArgumentParser(
        description="Copia tutti i video (storico e nuovi arrivi) da un gruppo a un tuo gruppo Telegram."
    )
    p.add_argument("--api-id", help="API ID di my.telegram.org (oppure env TG_API_ID)")
    p.add_argument("--api-hash", help="API HASH di my.telegram.org (oppure env TG_API_HASH)")
    p.add_argument("--telefono", help="Numero Telegram con +39... (oppure env TG_PHONE)")
    p.add_argument("--sessione", help="StringSession Telethon per GitHub Actions (oppure env TG_SESSION)")
    p.add_argument("--genera-sessione", action="store_true",
                   help="Esegue il login una volta sola e stampa TG_SESSION e gli ID dei gruppi")
    p.add_argument("--da", default=os.environ.get("TG_DA") or None, help="Gruppo/canale sorgente (ID, @nome o parte titolo)")
    p.add_argument("--a", default=os.environ.get("TG_A") or None, help="Tuo gruppo destinazione (ID, @nome o parte titolo)")
    p.add_argument("--limite", type=int, default=0, help="Massimo N messaggi da leggere nello storico (0 = tutti)")
    p.add_argument("--secondi-max", type=int, default=int(os.environ.get("TG_SECONDI_MAX") or 0),
                   help="Durata massima del turno in secondi prima di salvare e uscire (0 = infinito)")
    p.add_argument("--pausa", type=float, default=float(os.environ.get("TG_PAUSA") or PAUSA_INVIO_DEFAULT),
                   help="Secondi di attesa tra un video e l'altro (default 2.5)")
    p.add_argument("--stato", default=os.environ.get("TG_STATO") or STATO_FILE_DEFAULT,
                   help="File JSON di stato per riprendere senza duplicati")
    p.add_argument("--con-didascalia", action="store_true", default=env_bool("TG_DIDASCALIE", False),
                   help="Mantieni le didascalie originali dei video")
    p.add_argument("--includi-gif", action="store_true", default=env_bool("TG_GIF", False),
                   help="Copia anche eventuali GIF animate")
    p.add_argument("--anche-nuovi", action="store_true", default=env_bool("TG_ANCHE_NUOVI", False),
                   help="Dopo lo storico resta acceso per copiare subito anche i nuovi video")
    p.add_argument("--solo-nuovi", action="store_true", default=env_bool("TG_SOLO_NUOVI", False),
                   help="Salta lo storico e copia solo i nuovi video da adesso in poi")
    p.add_argument("--simula", action="store_true", default=env_bool("TG_SIMULA", False),
                   help="Solo conteggio di prova senza inviare nulla")
    p.add_argument("--si", action="store_true", default=env_bool("TG_SI", False),
                   help="Salta la richiesta di conferma finale")
    args = p.parse_args(argv)

    try:
        return asyncio.run(esegui(args))
    except KeyboardInterrupt:
        print("\nInterrotto dall'utente.")
        return 130
    except Exception as e:
        print("\nErrore: {}".format(e))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
