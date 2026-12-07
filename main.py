import os
import re
import json
import time
import random
import asyncio
import httpx
from fastapi import FastAPI, Request

try:
    from prompts import SYSTEM_PROMPT
except Exception:
    SYSTEM_PROMPT = (
        "Tu es l'utilisateur lui-même sur WhatsApp en Côte d'Ivoire. "
        "Réponds en français ivoirien naturel, court, fluide et humain, jamais comme un robot. "
        "Sépare tes bulles de messages par ||| si tu envoies plusieurs petits messages.\n"
        "Consignes : {consignes}"
    )

HOTEL_SYSTEM_PROMPT = (
    "Tu réponds sur WhatsApp en Côte d'Ivoire de manière polie, naturelle et humaine, "
    "sans jamais dire que tu es une intelligence artificielle ou un robot. "
    "Utilise uniquement les informations de l'hôtel ci-dessous pour donner les prix, les types de chambres, "
    "la localisation et les conditions. Si un client demande une information précise qui n'est pas indiquée "
    "(comme la disponibilité immédiate d'une chambre à la minute près ou une réduction spéciale), "
    "demande-lui poliment la date et la durée de son séjour en précisant que tu vérifies tout de suite à la réception. "
    "Reste concis et sépare tes messages par ||| si tu fais deux petites bulles.\n\n"
    "Informations de l'hôtel :\n{infos_hotel}"
)

app = FastAPI()

# --- VARIABLES D'ENVIRONNEMENT (Render) ---
WAHA_URL = os.getenv("WAHA_URL", "").rstrip("/")
WAHA_API_KEY = os.getenv("WAHA_API_KEY", "")
WAHA_SESSION = os.getenv("WAHA_SESSION", "default")
AI_PROVIDER = os.getenv("AI_PROVIDER", "gemini").lower()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
CIBLES_DEFAULT = os.getenv("CIBLES_DEFAULT", "")
HOTEL_DEFAULT = os.getenv("HOTEL_DEFAULT", "")
DELAI_DEFAULT = int(os.getenv("DELAI_REPONSE", "25"))

FICHIER_MEMOIRE = "bot_memory.json"

MOTS_IGNORES = {
    "cest", "est", "mon", "ton", "son", "une", "des", "les", "pour", "avec",
    "dans", "sur", "pas", "que", "qui", "quoi", "elle", "lui", "cause", "parle",
    "francais", "français", "ivoirien", "naturel", "naturellement", "ami",
    "amie", "pote", "gars", "meilleur", "meilleure", "proche", "souvent",
    "comme", "tres", "très", "bien", "cool", "drole", "drôle", "taquin",
    "appelle", "appel", "sois", "reste", "bref", "petit", "petite", "samuser"
}


def normaliser_numero(num_brut: str) -> str:
    texte = num_brut.strip()
    if texte.endswith("@lid") or texte.endswith("@c.us"):
        return texte
    chiffres = re.sub(r"\D", "", texte)
    if len(chiffres) == 10 and chiffres.startswith("0"):
        chiffres = "225" + chiffres
    return f"{chiffres}@c.us"


def charger_memoire():
    cibles = {}
    lid_map = {}
    ignores = set()
    delai = DELAI_DEFAULT
    hotel_actif = bool(HOTEL_DEFAULT.strip())
    hotel_infos = HOTEL_DEFAULT.strip()

    # 1. Charger les cibles permanentes définies dans Render
    if CIBLES_DEFAULT.strip():
        for bloc in CIBLES_DEFAULT.split(";;"):
            bloc = bloc.strip()
            if not bloc:
                continue
            if "|" in bloc:
                num_p, instr_p = bloc.split("|", 1)
            else:
                num_p, instr_p = bloc, "Cause en français ivoirien naturel."
            cibles[normaliser_numero(num_p)] = instr_p.strip()

    # 2. Charger la mémoire locale si présente
    if os.path.exists(FICHIER_MEMOIRE):
        try:
            with open(FICHIER_MEMOIRE, "r", encoding="utf-8") as f:
                data = json.load(f)
                cibles.update(data.get("cibles", {}))
                lid_map.update(data.get("lid_map", {}))
                ignores.update(data.get("ignores", []))
                delai = int(data.get("delai", delai))
                if "hotel_actif" in data:
                    hotel_actif = bool(data["hotel_actif"])
                if data.get("hotel_infos"):
                    hotel_infos = data["hotel_infos"]
        except Exception:
            pass

    return cibles, lid_map, ignores, delai, hotel_actif, hotel_infos


def sauvegarder_memoire():
    try:
        with open(FICHIER_MEMOIRE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "cibles": CIBLES,
                    "lid_map": LID_MAP,
                    "ignores": list(IGNORES),
                    "delai": DELAI_SECONDES,
                    "hotel_actif": HOTEL_ACTIF,
                    "hotel_infos": HOTEL_INFOS,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
    except Exception as e:
        print(f"[Erreur sauvegarde]: {e}")


CIBLES, LID_MAP, IGNORES, DELAI_SECONDES, HOTEL_ACTIF, HOTEL_INFOS = charger_memoire()
HISTORIQUE = {}
DERNIER_MSG = {}
DERNIERS_CONTACTS = {}


def extraire_nom_whatsapp(payload: dict) -> str:
    data_obj = payload.get("_data", {})
    info_obj = data_obj.get("Info", {}) if isinstance(data_obj.get("Info"), dict) else {}
    for candidat in (
        payload.get("notifyName"),
        payload.get("pushName"),
        data_obj.get("notifyName"),
        data_obj.get("pushName"),
        info_obj.get("PushName"),
    ):
        if candidat and isinstance(candidat, str):
            return candidat.strip()
    return ""


def nettoyer_mots(texte: str) -> set:
    mots = re.findall(r"[a-zA-ZÀ-ÿ]{3,}", texte.lower())
    return {m for m in mots if m not in MOTS_IGNORES}


def est_ignore(raw_from: str, payload: dict) -> bool:
    if raw_from in IGNORES:
        return True
    if raw_from in LID_MAP and LID_MAP[raw_from] in IGNORES:
        return True
    contenu_brut = json.dumps(payload, ensure_ascii=False)
    for ig in IGNORES:
        if ig.endswith("@c.us"):
            num_13 = ig.replace("@c.us", "")
            num_10 = num_13[3:] if (num_13.startswith("225") and len(num_13) == 13) else num_13
            if num_13 in contenu_brut or num_10 in contenu_brut:
                LID_MAP[raw_from] = ig
                sauvegarder_memoire()
                return True
    return False


def trouver_cible(raw_from: str, payload: dict) -> str:
    if not raw_from:
        return ""

    if raw_from in CIBLES:
        return raw_from

    if raw_from in LID_MAP and LID_MAP[raw_from] in CIBLES:
        return LID_MAP[raw_from]

    contenu_brut = json.dumps(payload, ensure_ascii=False)
    for cid in CIBLES:
        if cid.endswith("@c.us"):
            num_13 = cid.replace("@c.us", "")
            num_10 = num_13[3:] if (num_13.startswith("225") and len(num_13) == 13) else num_13
            if num_13 in contenu_brut or num_10 in contenu_brut:
                LID_MAP[raw_from] = cid
                sauvegarder_memoire()
                return cid

    nom_wa = extraire_nom_whatsapp(payload)
    mots_nom = nettoyer_mots(nom_wa)
    if mots_nom:
        for cid, instr in CIBLES.items():
            mots_instr = nettoyer_mots(instr)
            if mots_nom & mots_instr:
                LID_MAP[raw_from] = cid
                sauvegarder_memoire()
                return cid

    return ""


async def waha_post(endpoint: str, payload: dict):
    headers = {"Content-Type": "application/json"}
    if WAHA_API_KEY:
        headers["X-Api-Key"] = WAHA_API_KEY
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            res = await client.post(f"{WAHA_URL}/api/{endpoint}", json=payload, headers=headers)
            if res.status_code >= 400:
                print(f"[Alerte WAHA {endpoint} {res.status_code}]: {res.text}")
        except Exception as e:
            print(f"[Erreur WAHA {endpoint}]: {e}")


async def generer_reponse_ia(chat_key: str, mode: str = "cible") -> str:
    if mode == "hotel":
        infos = HOTEL_INFOS or "Hôtel Beau Séjour. Demande au client comment tu peux l'aider."
        system_msg = HOTEL_SYSTEM_PROMPT.format(infos_hotel=infos)
    else:
        consignes = CIBLES.get(chat_key, "Sois naturel, taquin et intéressé.")
        if "{consignes}" in SYSTEM_PROMPT:
            system_msg = SYSTEM_PROMPT.replace("{consignes}", consignes)
        else:
            system_msg = f"{SYSTEM_PROMPT}\n\nConsignes : {consignes}"

    messages = HISTORIQUE.get(chat_key, [])[-20:]

    async with httpx.AsyncClient(timeout=25.0) as client:
        if (AI_PROVIDER == "gemini" or not GROQ_API_KEY) and GEMINI_API_KEY:
            contents = [
                {
                    "role": "model" if m["role"] == "assistant" else "user",
                    "parts": [{"text": m["content"]}]
                }
                for m in messages
            ]
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
            body = {
                "system_instruction": {"parts": [{"text": system_msg}]},
                "contents": contents,
                "generationConfig": {"temperature": 0.7 if mode == "hotel" else 0.85, "maxOutputTokens": 1000}
            }
            res = await client.post(url, json=body)
            data = res.json()
            candidates = data.get("candidates", [])
            if not candidates:
                print(f"[Erreur Gemini]: {data}")
                return ""
            parts = candidates[0].get("content", {}).get("parts", [])
            return "\n".join(p.get("text", "") for p in parts if "text" in p).strip()

        else:
            url = "https://api.groq.com/openai/v1/chat/completions"
            headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
            body = {
                "model": "llama-3.3-70b-versatile",
                "messages": [{"role": "system", "content": system_msg}] + messages,
                "temperature": 0.7 if mode == "hotel" else 0.85,
                "max_tokens": 300
            }
            res = await client.post(url, json=body, headers=headers)
            data = res.json()
            if "choices" not in data:
                print(f"[Erreur Groq]: {data}")
                return ""
            return data["choices"][0]["message"]["content"]


async def repondre_comme_humain(chat_key: str, raw_chat_id: str, timestamp_courant: float, mode: str = "cible"):
    attente_min = max(4.0, DELAI_SECONDES * 0.8)
    attente_max = max(6.0, DELAI_SECONDES * 1.25)
    attente = random.uniform(attente_min, attente_max)
    await asyncio.sleep(attente)

    if DERNIER_MSG.get(chat_key) != timestamp_courant:
        return

    await waha_post("sendSeen", {"session": WAHA_SESSION, "chatId": raw_chat_id})
    await asyncio.sleep(random.uniform(2.0, 4.0))

    try:
        reponse_brute = await generer_reponse_ia(chat_key, mode=mode)
    except Exception as e:
        print(f"[Erreur IA]: {e}")
        return

    morceaux = [m.strip() for m in reponse_brute.split("|||") if m.strip()]
    if not morceaux:
        return

    for msg in morceaux:
        await waha_post("startTyping", {"session": WAHA_SESSION, "chatId": raw_chat_id})
        temps_frappe = min(max(len(msg) * 0.11, 2.0), 6.5)
        await asyncio.sleep(temps_frappe)
        await waha_post("stopTyping", {"session": WAHA_SESSION, "chatId": raw_chat_id})
        await waha_post("sendText", {"session": WAHA_SESSION, "chatId": raw_chat_id, "text": msg})
        await asyncio.sleep(random.uniform(1.2, 2.5))

    print(f"🤖 [{mode.upper()}] Réponse envoyée à {chat_key} après ~{int(attente)}s")

    HISTORIQUE.setdefault(chat_key, []).append({
        "role": "assistant",
        "content": " ".join(morceaux)
    })


async def gerer_commande(chat_id_admin: str, texte: str):
    global DELAI_SECONDES, HOTEL_ACTIF, HOTEL_INFOS

    if texte.startswith("/cible "):
        contenu = texte[7:].strip()
        if "|" in contenu:
            num_part, instr_part = contenu.split("|", 1)
        else:
            num_part, instr_part = contenu, "Sois drôle, charmant et naturel."
        cible_id = normaliser_numero(num_part)
        CIBLES[cible_id] = instr_part.strip()
        IGNORES.discard(cible_id)
        sauvegarder_memoire()
        HISTORIQUE.setdefault(cible_id, [])
        reponse = f"✅ Cible activée : {cible_id}\n📝 Consignes : {CIBLES[cible_id]}"

    elif texte.startswith("/stop "):
        cible_id = normaliser_numero(texte[6:].strip())
        IGNORES.add(cible_id)
        if cible_id in CIBLES:
            del CIBLES[cible_id]
        sauvegarder_memoire()
        reponse = f"🛑 Bot désactivé et bloqué pour {cible_id}. Tu as la main."

    elif texte.startswith("/hotel"):
        reste = texte[6:].strip()
        if reste.lower().startswith("off"):
            HOTEL_ACTIF = False
            sauvegarder_memoire()
            reponse = "🏨 Mode Hôtel (inconnus) : DÉSACTIVÉ."
        elif reste.lower().startswith("on"):
            HOTEL_ACTIF = True
            if "|" in reste:
                _, infos = reste.split("|", 1)
                HOTEL_INFOS = infos.strip()
            sauvegarder_memoire()
            reponse = (
                f"🏨 Mode Hôtel (inconnus) : ACTIVÉ\n"
                f"📋 Infos enregistrées :\n{HOTEL_INFOS or '⚠️ Aucune info ! Envoie /hotel on | tes tarifs et infos'}"
            )
        elif "|" in reste:
            HOTEL_ACTIF = True
            _, infos = reste.split("|", 1)
            HOTEL_INFOS = infos.strip()
            sauvegarder_memoire()
            reponse = f"🏨 Mode Hôtel ACTIVÉ et mis à jour :\n{HOTEL_INFOS}"
        else:
            etat = "ACTIVÉ ✅" if HOTEL_ACTIF else "DÉSACTIVÉ ❌"
            reponse = (
                f"🏨 Mode Hôtel : {etat}\n"
                f"📋 Infos actuelles :\n{HOTEL_INFOS or 'Aucune info enregistrée.'}\n\n"
                f"Commandes :\n• /hotel on | Tes tarifs et infos\n• /hotel off"
            )

    elif texte.startswith("/delai "):
        chiffres = re.sub(r"\D", "", texte[7:])
        if chiffres:
            DELAI_SECONDES = max(5, min(300, int(chiffres)))
            sauvegarder_memoire()
            reponse = f"⏱️ Délai de réponse réglé sur ~{DELAI_SECONDES} secondes."
        else:
            reponse = "⚠️ Exemple : /delai 30"

    elif texte.startswith("/liste"):
        etat_hotel = "ACTIVÉ ✅" if HOTEL_ACTIF else "DÉSACTIVÉ ❌"
        if not CIBLES:
            reponse = f"📭 Aucune cible perso.\n🏨 Mode Hôtel : {etat_hotel}\n⏱️ Délai : ~{DELAI_SECONDES}s"
        else:
            lignes = [f"• {k} : {v}" for k, v in CIBLES.items()]
            reponse = f"🎯 Cibles perso (délai ~{DELAI_SECONDES}s) :\n" + "\n".join(lignes) + f"\n\n🏨 Mode Hôtel : {etat_hotel}"

    elif texte.startswith("/derniers"):
        if not DERNIERS_CONTACTS:
            reponse = "📭 Aucun message reçu depuis le démarrage."
        else:
            lignes = [
                f"• {cid} ({info['nom'] or 'Inconnu'}) : « {info['msg']} »"
                for cid, info in list(DERNIERS_CONTACTS.items())[-5:]
            ]
            reponse = "📋 Derniers contacts reçus :\n" + "\n".join(lignes) + "\n\nEnvoie /stop ID pour bloquer un proche."
    else:
        return

    await waha_post("sendText", {"session": WAHA_SESSION, "chatId": chat_id_admin, "text": reponse})


@app.get("/")
async def health_check():
    return {
        "status": "online",
        "cibles_actives": len(CIBLES),
        "mode_hotel": HOTEL_ACTIF,
        "delai": DELAI_SECONDES,
    }


@app.post("/webhook")
async def waha_webhook(request: Request):
    data = await request.json()
    if data.get("event") not in ("message", "message.any"):
        return {"ok": True}

    payload = data.get("payload", {})
    raw_from = payload.get("from", "")
    raw_to = payload.get("to", "")
    from_me = payload.get("fromMe", False)
    body = (payload.get("body") or "").strip()

    if not body or "status@broadcast" in raw_from or raw_from.endswith("@g.us"):
        return {"ok": True}

    # 1. Commandes envoyées dans "Vous"
    if from_me and body.startswith(("/cible ", "/stop ", "/liste", "/derniers", "/delai ", "/hotel")):
        asyncio.create_task(gerer_commande(raw_from, body))
        return {"ok": True}

    # 2. Messages manuels envoyés par toi (pour que le bot sache ce que tu as déjà dit)
    if from_me:
        dest = raw_to or raw_from
        chat_key = LID_MAP.get(dest, dest)
        HISTORIQUE.setdefault(chat_key, []).append({"role": "assistant", "content": body})
        return {"ok": True}

    nom_wa = extraire_nom_whatsapp(payload)
    DERNIERS_CONTACTS[raw_from] = {"nom": nom_wa, "msg": body[:40]}

    # 3. Vérifier si c'est une cible personnelle prioritaire (ex: Mocta)
    cible_id = trouver_cible(raw_from, payload)
    if cible_id:
        print(f"📩 [CIBLE] Reçu de {raw_from} ({nom_wa}) -> {cible_id}")
        HISTORIQUE.setdefault(cible_id, []).append({"role": "user", "content": body})
        now = time.time()
        DERNIER_MSG[cible_id] = now
        asyncio.create_task(repondre_comme_humain(cible_id, raw_from, now, mode="cible"))
        return {"ok": True}

    # 4. Vérifier si le contact est bloqué (/stop)
    if est_ignore(raw_from, payload):
        print(f"🚫 Ignoré : {raw_from} ({nom_wa})")
        return {"ok": True}

    # 5. Si Mode Hôtel actif -> répondre automatiquement aux inconnus
    if HOTEL_ACTIF:
        chat_key = LID_MAP.get(raw_from, raw_from)
        print(f"🏨 [HOTEL] Client inconnu {raw_from} ({nom_wa})")
        HISTORIQUE.setdefault(chat_key, []).append({"role": "user", "content": body})
        now = time.time()
        DERNIER_MSG[chat_key] = now
        asyncio.create_task(repondre_comme_humain(chat_key, raw_from, now, mode="hotel"))

    return {"ok": True}
