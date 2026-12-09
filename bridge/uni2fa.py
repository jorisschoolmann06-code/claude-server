"""
Zweiter Faktor (2FA) beim Shibboleth-Login der Uni Bremen.

Seit 01.12.2026 verlangt der IdP (idp.uni-bremen.de) nach dem Passwort einen zweiten Faktor.
WebAuthn (USB-Schlüssel/Passkey) kann der Server-Browser nicht bedienen. Deshalb registriert Joris
zusätzlich ein TOTP-Token (Authenticator-App) und trägt dessen geheimen Schlüssel auf der
Einrichtungsseite als STUDIP_TOTP ein. Daraus erzeugt der Server den 6-stelligen Code selbst.

Wird von bridge/server.py (studip_login) und /data/work/uni-sync/uni_sync.py benutzt.
Der Schlüssel wird nie ausgegeben oder geloggt.
"""
import asyncio, base64, hashlib, hmac, re, struct, time
from pathlib import Path

DIAG_DIR = Path("/data/work/studip-diag")
LETZTER = DIAG_DIR / "letztes_totp_fenster"  # nur die Fensternummer, kein Code

OTP_INPUT = ("input[autocomplete='one-time-code'], input[name*='otp' i], input[name*='totp' i], "
             "input[name*='code' i]:not([type=hidden]), input[name*='token' i]:not([type=hidden]), "
             "input[inputmode='numeric'], input[type='tel'], input[type='number']")
SUBMIT = ("button[name='_eventId_proceed'], input[name='_eventId_proceed'], "
          "button[type='submit']:not([name*='Restart' i]), input[type='submit']:not([name*='Restart' i])")
SWITCH_TEXT = re.compile(r"(TOTP|Authenticator|App[- ]?(Token|Code)|OTP|andere[sn]? (Token|Methode|Verfahren)|Code eingeben)", re.I)


def totp(secret_b32: str, t: float | None = None, step: int = 30, digits: int = 6) -> str:
    """RFC 6238 (SHA-1, 30 s, 6 Stellen) – so wie jede Authenticator-App."""
    s = re.sub(r"[\s-]", "", secret_b32).upper()
    s += "=" * ((8 - len(s) % 8) % 8)
    key = base64.b32decode(s)
    counter = int((time.time() if t is None else t) // step)
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    code = (struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


async def ist_2fa_seite(page) -> bool:
    if "idp.uni-bremen.de" not in page.url:
        return False
    try:
        titel = await page.title()
        txt = await page.evaluate("() => document.body ? document.body.innerText : ''")
    except Exception:
        return False
    return ("Zwei-Faktor" in txt or "Code eingeben" in titel or "WebAuthn" in txt
            or await page.locator("#get_web_authn_assertion").count() > 0)


async def _diag(page, name: str) -> str:
    """Seite für die Fehlersuche sichern (ohne Eingabewerte)."""
    try:
        DIAG_DIR.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(DIAG_DIR / f"{name}.png"), full_page=True)
        html = await page.evaluate("""() => { const c = document.documentElement.cloneNode(true);
            c.querySelectorAll('input').forEach(i => i.setAttribute('value', ''));
            return c.outerHTML; }""")
        (DIAG_DIR / f"{name}.html").write_text(html)
    except Exception:
        pass
    try:
        txt = await page.evaluate("() => document.body ? document.body.innerText : ''")
    except Exception:
        txt = ""
    return re.sub(r"\n{2,}", "\n", txt)[:700]


async def zweiter_faktor(page, secret_b32: str) -> dict:
    """Auf der 2FA-Seite des IdP auf TOTP wechseln (falls nötig), Code eintragen, absenden."""
    if not secret_b32:
        return {"ok": False, "status": "2FA verlangt",
                "hinweis": "Die Uni verlangt einen zweiten Faktor. Auf der Einrichtungsseite fehlt noch "
                           "STUDIP_TOTP (geheimer Schlüssel der Authenticator-App aus onlinetools.uni-bremen.de)."}
    feld = page.locator(OTP_INPUT).filter(has_not=page.locator("[type=hidden]"))
    # 1) Ist kein Codefeld da (z. B. WebAuthn ist vorausgewählt), auf TOTP umschalten.
    for _ in range(3):
        if await feld.count() and await feld.first.is_visible():
            break
        umgeschaltet = False
        # Auswahlliste mit Token?
        for sel in await page.locator("select").all():
            opts = await sel.locator("option").all_inner_texts()
            ziel = next((o for o in opts if re.search(r"TOTP|App|OTP", o, re.I)), None)
            if ziel:
                await sel.select_option(label=ziel); umgeschaltet = True
        # Radio-Buttons / Links / Buttons mit passendem Text
        if not umgeschaltet:
            for el in await page.locator("label, a, button, input[type=radio], input[type=submit]").all():
                try:
                    t = (await el.inner_text()) or (await el.get_attribute("value")) or ""
                except Exception:
                    t = ""
                if SWITCH_TEXT.search(t) and not re.search(r"neu starten|Restart", t, re.I):
                    await el.click(); umgeschaltet = True; break
        try: await page.wait_for_load_state("networkidle", timeout=10000)
        except Exception: pass
        if not umgeschaltet:
            break
    if not (await feld.count() and await feld.first.is_visible()):
        return {"ok": False, "status": "2FA-Seite: kein Codefeld gefunden",
                "seite": await _diag(page, "2fa_kein_codefeld"),
                "hinweis": "Screenshot/HTML liegen in /data/work/studip-diag/ (ohne Eingaben)."}
    # 2) Code erzeugen – nicht in den letzten 3 Sekunden eines 30-s-Fensters und nie zweimal
    #    denselben Code (der IdP lehnt einen schon benutzten Code ab).
    rest = 30 - (time.time() % 30)
    if rest < 3:
        await asyncio.sleep(rest + 0.5)
    fenster = int(time.time() // 30)
    try:
        zuletzt = int(LETZTER.read_text().strip())
    except Exception:
        zuletzt = -1
    if fenster <= zuletzt:
        await asyncio.sleep((zuletzt + 1) * 30 - time.time() + 0.5)
        fenster = int(time.time() // 30)
    try:
        DIAG_DIR.mkdir(parents=True, exist_ok=True); LETZTER.write_text(str(fenster))
    except Exception:
        pass
    await feld.first.fill(totp(secret_b32))
    btn = page.locator(SUBMIT)
    if await btn.count():
        await btn.first.click()
    else:
        await feld.first.press("Enter")
    try: await page.wait_for_load_state("networkidle", timeout=20000)
    except Exception: pass
    if await ist_2fa_seite(page) and await feld.count():
        return {"ok": False, "status": "2FA-Code abgelehnt", "seite": await _diag(page, "2fa_abgelehnt"),
                "hinweis": "Stimmt der Schlüssel STUDIP_TOTP? Uhrzeit des Servers prüfen."}
    return {"ok": True}
