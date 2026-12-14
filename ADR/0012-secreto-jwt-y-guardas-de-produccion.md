# ADR-0012 — Secreto JWT como archivo y guardas de producción al arrancar

## Estado

Aceptada · 2026-12-14 · Sprint 3

Complementa a ADR-0005 (verificación de JWT), ADR-0007 (emisión) y ADR-0009
(cuentas y sesiones). No cambia ninguna ruta, cuerpo, claim ni cookie: los
tokens y la cookie que emite el módulo son los mismos de antes.

## Contexto

En producción el M3 corre dentro del `docker-compose.prod.yml` del M4, que
construye la rama `dev`. El M4 comparte la clave JWT como el Docker Secret
`jwt_secret`, y sus tres verificadores (gateway, dashboard-api y
notifications-service) la leen con
`Path(JWT_SECRET_FILE).read_text(encoding="utf-8").strip()`. El M3 no sabía
leer archivos, así que el compose del M4 lo arranca con
`export JWT_SECRET_KEY="$(cat /run/secrets/jwt_secret)"`.

La prueba contra las imágenes reales del M4
(`scripts/verificacion_gateway_auth/run.sh`, 2026-12-14) mostró tres problemas
de ese arreglo, ninguno visible en la VPS actual pero todos posibles con un
cambio de despliegue:

1. **Dos reglas de lectura.** `$(cat)` solo quita los `\n` finales. Con un
   archivo que termina en `\r\n` (creado o editado en Windows) el M3 firma con
   `clave\r` y el M4 verifica con `clave`: el gateway responde 401 a todos los
   tokens de usuario y de servicio.
2. **Fallas silenciosas.** Si el M3 arranca sin la línea del compose (por
   ejemplo con el `CMD` del Dockerfile), usa el default `cambiame-en-.env`:
   arranca sano, `/health` responde 200 y el login devuelve 500. Peor, ese
   default es público y el M3 aceptaría tokens firmados con él en la red
   interna. La guarda de producción solo revisaba la clave al firmar, no al
   verificar.
3. **Cookie insegura en producción.** Nada impedía `AUTH_COOKIE_SECURE=false`
   con `APP_ENV=prod`, que es la tentación con la VPS servida por HTTP.

## Decisión

1. **`JWT_SECRET_FILE`.** Si se define, reemplaza a `JWT_SECRET_KEY` y se lee
   con la misma regla del M4 (`read_text("utf-8").strip()`). Un archivo
   ilegible o vacío impide arrancar, con el tipo de error y la ruta (nunca el
   contenido) y una pista del usuario del contenedor (`app`, uid 999).
2. **Validación al arrancar, no al firmar.** Con `APP_ENV=prod` el módulo no
   arranca si la clave es un valor de ejemplo o tiene menos de 32 bytes, ni si
   `AUTH_COOKIE_SECURE=false`. En cualquier entorno, `AUTH_COOKIE_SAMESITE=none`
   exige `Secure` (los navegadores rechazan la combinación) y `JWT_ALGORITHM`
   tiene que ser HS256, HS384 o HS512 (clave compartida; nunca `none`). La
   guarda al firmar se conserva por si alguien cambia los settings en caliente.
3. **Errores de configuración sin valores.** `hide_input_in_errors=True` en
   `Settings`: un error de validación no copia al log `JWT_SECRET_KEY`,
   `DATABASE_URL` ni los hashes de `AUTH_CLIENTS`.

## Consecuencias

- El M4 puede cambiar el arranque del M3 por `JWT_SECRET_FILE` y dejar de
  depender de `$(cat)`. El comando actual sigue funcionando: no hay que
  coordinar el despliegue.
- **Con la VPS por HTTP, la sesión no sobrevive a una recarga** hasta que el
  M4 termine TLS en NGINX: el navegador descarta la cookie `Secure`. Es lo que
  ya pasaba; lo que cambia es que ya no se puede "arreglar" bajando la cookie
  a no segura en producción. Para pruebas por HTTP queda `APP_ENV=dev`.
- `scripts/verificacion_issue11/run.sh`, que prueba por HTTP con curl, pasa a
  `APP_ENV=dev`.
- Un despliegue con la clave mal puesta deja de arrancar en vez de quedar
  "sano" con un login roto. Es intencional: falla temprano y con un mensaje.

## Alternativas descartadas

- **Seguir con `$(cat)` y documentar "sin CRLF".** El error es silencioso (401
  en todo) y depende de cómo se creó un archivo en otra máquina.
- **Permitir `AUTH_COOKIE_SECURE=false` en producción con una variable de
  escape.** Por HTTP las contraseñas y los JWT ya viajan en claro; la solución
  es HTTPS en el borde, no una cookie más débil.
