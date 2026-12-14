"""Chequeos de autenticación a través del gateway real del M4.

Lo corre run.sh dentro de la imagen del M3 (trae PyJWT), en la misma red que
el gateway, dashboard-api, notifications-service y el M3. Solo usa la
biblioteca estándar y PyJWT.

Variables de entorno:
    GW            URL del gateway (http://gateway:8000)
    ESCENARIO     completo | sesion
    ESPERADO_ME   código que se espera de GET /api/auth/me (escenario sesion)
    UI_ORIGIN     origen permitido de la UI (CORS y AUTH_ALLOWED_ORIGINS)
    JWT_ISSUER    iss que espera el M4 (vacío = ninguno)
    JWT_AUDIENCE  aud que espera el M4 (vacío = ninguno)
    CLIENT_ID / CLIENT_SECRET  cliente de servicio registrado en el M3
    OBSERVADOS    archivo donde se anotan los tokens vistos, para que run.sh
                  confirme que no aparecen en los logs

La cookie de sesión se manda explícita en la cabecera Cookie, como lo haría
un navegador por HTTPS. Sale con código 1 si algún chequeo falla.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from pathlib import Path

import jwt

GW = os.environ["GW"].rstrip("/")
ESCENARIO = os.environ.get("ESCENARIO", "completo")
UI = os.environ.get("UI_ORIGIN", "http://ui.pubtube.test")
ISS = os.environ.get("JWT_ISSUER", "")
AUD = os.environ.get("JWT_AUDIENCE", "")
# La clave se lee con la regla del M4, solo para fabricar tokens inválidos.
SECRETO = Path("/run/secrets/jwt_secret").read_text(encoding="utf-8").strip()
OBSERVADOS = Path(os.environ.get("OBSERVADOS", "/work/observados.txt"))

fallas = 0
observados: list[str] = []


class Resp:
    def __init__(self, status, headers, body: bytes):
        self.status = status
        self.headers = headers
        self.text = body.decode("utf-8", "replace")
        try:
            self.json = json.loads(self.text) if self.text else None
        except ValueError:
            self.json = None

    def cookie(self) -> str | None:
        """Valor de pubtube_refresh en el Set-Cookie, o None si no vino."""
        for linea in self.headers.get_all("Set-Cookie") or []:
            c = SimpleCookie()
            c.load(linea)
            if "pubtube_refresh" in c:
                return c["pubtube_refresh"].value
        return None

    def set_cookie(self) -> str:
        return "; ".join(self.headers.get_all("Set-Cookie") or [])


def pedir(metodo, ruta, *, token=None, cookie=None, csrf=False, origin=None,
          body=None, form=None, headers=None) -> Resp:
    h = {"X-Correlation-Id": str(uuid.uuid4())}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        h["Authorization"] = f"Bearer {token}"
    if cookie:
        h["Cookie"] = f"pubtube_refresh={cookie}"
    if csrf:
        h["X-CSRF-Protection"] = "1"
    if origin:
        h["Origin"] = origin
    h.update(headers or {})
    req = urllib.request.Request(GW + ruta, data=data, method=metodo, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return Resp(r.status, r.headers, r.read())
    except urllib.error.HTTPError as e:
        return Resp(e.code, e.headers, e.read())


def check(nombre, ok, detalle=""):
    global fallas
    if not ok:
        fallas += 1
    print(f"{'PASS' if ok else 'FAIL'}  {nombre}" + (f"  [{detalle}]" if detalle else ""))


def info(nombre, detalle):
    print(f"INFO  {nombre}  [{detalle}]")


def token_firmado(**claims) -> str:
    ahora = datetime.now(timezone.utc)
    base = {"sub": str(uuid.uuid4()), "kind": "user", "role": "user",
            "iat": ahora, "exp": ahora + timedelta(minutes=5)}
    if ISS:
        base["iss"] = ISS
    if AUD:
        base["aud"] = AUD
    base.update(claims)
    base = {k: v for k, v in base.items() if v is not None}
    return jwt.encode(base, SECRETO, algorithm="HS256")


def registrar_y_entrar(nombre: str, remember=True) -> tuple[dict, Resp]:
    email = f"{nombre}-{uuid.uuid4().hex[:8]}@example.com"
    r = pedir("POST", "/api/auth/register",
              body={"displayName": nombre, "email": email, "password": "clave-segura-1"})
    check(f"register {nombre} → 201", r.status == 201, str(r.status))
    cuenta = (r.json or {}).get("data", {})
    login = pedir("POST", "/api/auth/login",
                  body={"email": email, "password": "clave-segura-1", "remember": remember})
    cuenta["email"] = email
    return cuenta, login


def escenario_sesion() -> None:
    """Login y /me a través del gateway: mide solo si el M4 acepta el token."""
    esperado = int(os.environ.get("ESPERADO_ME", "200"))
    _, login = registrar_y_entrar("variante")
    # El cuerpo solo se muestra si falló: el de un login correcto trae el token.
    check("login → 200", login.status == 200,
          str(login.status) if login.status == 200 else f"{login.status} {login.text[:120]}")
    if login.status != 200:
        return
    token = login.json["access_token"]
    observados.append(token)
    me = pedir("GET", "/api/auth/me", token=token)
    check(f"gateway → GET /api/auth/me → {esperado}", me.status == esperado,
          f"{me.status} {me.text[:100]}")
    noti = pedir("GET", "/api/notifications", token=token)
    check(f"gateway → notifications-service → {esperado}", noti.status == esperado,
          f"{noti.status} {noti.text[:100]}")


def escenario_completo() -> None:
    # --- A. Registro y login --------------------------------------------
    ana, login = registrar_y_entrar("ana")
    check("register: cuenta {id,email,displayName,role,createdAt}",
          set(ana) == {"id", "email", "displayName", "role", "createdAt"}, str(sorted(ana)))
    check("login → 200", login.status == 200, str(login.status))
    body = login.json or {}
    check("login: cuerpo {access_token, token_type, expires_in}",
          set(body) == {"access_token", "token_type", "expires_in"}
          and body.get("token_type") == "Bearer", str(sorted(body)))
    check("login: Cache-Control no-store", login.headers.get("Cache-Control") == "no-store")
    sc = login.set_cookie()
    attrs = [a.strip().lower() for a in sc.split(";")]
    check("cookie: pubtube_refresh HttpOnly Secure SameSite=strict Path=/api/auth sin Domain",
          sc.startswith("pubtube_refresh=") and "httponly" in attrs and "secure" in attrs
          and "samesite=strict" in attrs and "path=/api/auth" in attrs
          and not any(a.startswith("domain=") for a in attrs),
          sc.split(";", 1)[1].strip() if ";" in sc else sc)
    access = body["access_token"]
    cookie1 = login.cookie()
    observados.extend([access, cookie1])

    claims = jwt.decode(access, options={"verify_signature": False})
    alg = jwt.get_unverified_header(access).get("alg")
    sub_uuid = True
    try:
        uuid.UUID(claims["sub"])
    except (KeyError, ValueError):
        sub_uuid = False
    esperados = {"sub", "role", "kind", "iat", "exp", "jti"} | ({"iss"} if ISS else set()) | (
        {"aud"} if AUD else set())
    check("JWT: alg HS256, claims " + ",".join(sorted(esperados)),
          alg == "HS256" and set(claims) == esperados, f"{alg} {sorted(claims)}")
    check("JWT: sub UUID, kind user, role user, exp-iat = expires_in",
          sub_uuid and claims.get("kind") == "user" and claims.get("role") == "user"
          and claims["exp"] - claims["iat"] == body["expires_in"] and claims["sub"] == ana["id"])

    # --- B. El M4 acepta el token de usuario ------------------------------
    me = pedir("GET", "/api/auth/me", token=access)
    check("gateway JWT + M3 → GET /api/auth/me → 200", me.status == 200, str(me.status))
    noti = pedir("GET", "/api/notifications", token=access)
    check("gateway JWT + notifications-service → 200", noti.status == 200,
          f"{noti.status} {noti.text[:80]}")
    dash = pedir("GET", "/api/dashboard", token=access)
    code = (dash.json or {}).get("code")
    check("gateway JWT + dashboard-api: token aceptado (ni 401 ni 403)",
          dash.status not in (401, 403), f"{dash.status} {code}")
    health = pedir("GET", "/api/publish/health", token=access)
    check("gateway → GET /api/publish/health → 200", health.status == 200, str(health.status))
    sin_token = pedir("GET", "/api/dashboard")
    check("gateway sin token → /api/dashboard 401", sin_token.status == 401)

    # --- C. Publicaciones: solo las propias -------------------------------
    beto, login_beto = registrar_y_entrar("beto")
    token_beto = (login_beto.json or {}).get("access_token")
    observados.append(token_beto or "")
    cuando = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    prog = pedir("POST", "/api/publish/schedule", token=access,
                 body={"contentId": f"c-{uuid.uuid4().hex[:8]}", "scheduleAt": cuando,
                       "timezone": "America/Santiago"})
    check("ana programa una publicación → 202", prog.status == 202,
          f"{prog.status} {prog.text[:100]}")
    pid = (prog.json or {}).get("publishId", "x")
    propia = pedir("GET", f"/api/publish/{pid}/status", token=access)
    check("ana ve su publicación → 200", propia.status == 200, str(propia.status))
    ajena = pedir("GET", f"/api/publish/{pid}/status", token=token_beto)
    check("beto no ve la de ana → 404", ajena.status == 404, str(ajena.status))
    lista = pedir("GET", "/api/publish?limit=5", token=access)
    info("GET /api/publish (historial, ADR-0011) a través del gateway",
         f"{lista.status}: el gateway {'no ' if lista.status in (404, 405) else ''}publica la ruta")

    # --- D. Recarga de la página: refresh con la cookie ---------------------
    r = pedir("POST", "/api/auth/refresh", cookie=cookie1, csrf=True, origin=UI)
    check("refresh (recarga) → 200 con token nuevo", r.status == 200
          and (r.json or {}).get("access_token") not in (None, access), str(r.status))
    access2 = (r.json or {}).get("access_token", "")
    cookie2 = r.cookie()
    observados.extend([access2, cookie2 or ""])
    check("refresh: cookie rotada", bool(cookie2) and cookie2 != cookie1)
    me2 = pedir("GET", "/api/auth/me", token=access2)
    check("GET /api/auth/me con el token renovado → 200 misma cuenta",
          me2.status == 200 and (me2.json or {}).get("data", {}).get("id") == ana["id"])
    check("reusar la cookie anterior → 401",
          pedir("POST", "/api/auth/refresh", cookie=cookie1, csrf=True).status == 401)
    check("el reuso revoca también la cookie vigente → 401",
          pedir("POST", "/api/auth/refresh", cookie=cookie2, csrf=True).status == 401)

    # --- E. Logout ----------------------------------------------------------
    login3 = pedir("POST", "/api/auth/login",
                   body={"email": ana["email"], "password": "clave-segura-1"})
    cookie3 = login3.cookie()
    access3 = (login3.json or {}).get("access_token", "")
    observados.extend([cookie3 or "", access3])
    check("login sin remember: cookie de sesión (sin Max-Age)",
          "max-age" not in login3.set_cookie().lower(), login3.set_cookie().split(";", 1)[-1])
    out = pedir("POST", "/api/auth/logout", cookie=cookie3, csrf=True, origin=UI)
    check("logout → 204 y borra la cookie",
          out.status == 204 and "max-age=0" in out.set_cookie().lower(), str(out.status))
    check("refresh tras logout → 401",
          pedir("POST", "/api/auth/refresh", cookie=cookie3, csrf=True).status == 401)
    check("el JWT emitido sigue valiendo hasta su exp (ADR-0009)",
          pedir("GET", "/api/auth/me", token=access3).status == 200)

    # --- F. CSRF, cookie y CORS -----------------------------------------------
    _, login4 = registrar_y_entrar("carla")
    cookie4 = login4.cookie()
    observados.append(cookie4 or "")
    sin_csrf = pedir("POST", "/api/auth/refresh", cookie=cookie4)
    check("refresh sin X-CSRF-Protection → 403 UNAUTHORIZED",
          sin_csrf.status == 403 and (sin_csrf.json or {}).get("code") == "UNAUTHORIZED")
    check("refresh sin cookie → 401",
          pedir("POST", "/api/auth/refresh", csrf=True).status == 401)
    check("refresh con Origin no permitido → 403",
          pedir("POST", "/api/auth/refresh", cookie=cookie4, csrf=True,
                origin="https://atacante.example").status == 403)
    check("la sesión sobrevive a los intentos rechazados → 200",
          pedir("POST", "/api/auth/refresh", cookie=cookie4, csrf=True, origin=UI).status == 200)
    pre = pedir("OPTIONS", "/api/auth/refresh", origin=UI,
                headers={"Access-Control-Request-Method": "POST",
                         "Access-Control-Request-Headers": "x-csrf-protection,content-type"})
    check("preflight CORS desde la UI → 200, origen exacto y credenciales",
          pre.status == 200 and pre.headers.get("Access-Control-Allow-Origin") == UI
          and pre.headers.get("Access-Control-Allow-Credentials") == "true",
          f"{pre.status} {pre.headers.get('Access-Control-Allow-Origin')}")
    pre_mal = pedir("OPTIONS", "/api/auth/refresh", origin="https://atacante.example",
                    headers={"Access-Control-Request-Method": "POST"})
    check("preflight desde otro origen: sin Access-Control-Allow-Origin",
          pre_mal.headers.get("Access-Control-Allow-Origin") is None, str(pre_mal.status))

    # --- G. Tokens inválidos: el gateway los corta -----------------------------
    vencido = token_firmado(exp=datetime.now(timezone.utc) - timedelta(seconds=5))
    check("JWT vencido → 401", pedir("GET", "/api/auth/me", token=vencido).status == 401)
    otra = jwt.encode(jwt.decode(access2, options={"verify_signature": False}),
                      "f" * 64, algorithm="HS256")
    check("JWT con otra firma → 401", pedir("GET", "/api/auth/me", token=otra).status == 401)
    h, p, _ = access2.split(".")
    nones = jwt.encode({"sub": ana["id"], "kind": "user", "exp": 9999999999}, None,
                       algorithm="none")
    check("JWT alg none → 401", pedir("GET", "/api/auth/me", token=nones).status == 401)
    check("JWT con la firma recortada → 401",
          pedir("GET", "/api/auth/me", token=f"{h}.{p}.").status == 401)
    sin_sub = token_firmado(sub=None)
    check("JWT sin sub → 401", pedir("GET", "/api/auth/me", token=sin_sub).status == 401)

    # --- H. Token de servicio ------------------------------------------------
    cid, csecret = os.environ.get("CLIENT_ID"), os.environ.get("CLIENT_SECRET")
    if cid and csecret:
        t = pedir("POST", "/api/auth/token",
                  form={"grant_type": "client_credentials", "client_id": cid,
                        "client_secret": csecret})
        check("POST /api/auth/token (client credentials) → 200", t.status == 200, str(t.status))
        st = (t.json or {}).get("access_token", "")
        observados.append(st)
        c = jwt.decode(st, options={"verify_signature": False}) if st else {}
        check("token de servicio: kind service, sub = client_id",
              c.get("kind") == "service" and c.get("sub") == cid)
        check("servicio → /api/publish/health 200",
              pedir("GET", "/api/publish/health", token=st).status == 200)
        check("servicio → /api/auth/me 403 (no es una persona)",
              pedir("GET", "/api/auth/me", token=st).status == 403)
        n = pedir("GET", "/api/notifications", token=st)
        check("servicio → notifications 403 USER_IDENTITY_REQUIRED",
              n.status == 403 and (n.json or {}).get("code") == "USER_IDENTITY_REQUIRED",
              f"{n.status} {(n.json or {}).get('code')}")
        d = pedir("GET", "/api/dashboard", token=st)
        check("servicio → dashboard 403 USER_IDENTITY_REQUIRED",
              d.status == 403 and (d.json or {}).get("code") == "USER_IDENTITY_REQUIRED",
              f"{d.status} {(d.json or {}).get('code')}")


def main() -> int:
    if ESCENARIO == "sesion":
        escenario_sesion()
    else:
        escenario_completo()
    OBSERVADOS.parent.mkdir(parents=True, exist_ok=True)
    with OBSERVADOS.open("a", encoding="utf-8") as f:
        f.writelines(v + "\n" for v in observados if v)
    print(f"--- {ESCENARIO}: {'OK' if fallas == 0 else f'{fallas} chequeo(s) fallaron'}")
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(main())
