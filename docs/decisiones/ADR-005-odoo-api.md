# ADR-005 · API externa de Odoo y usuario técnico de mínimo privilegio

- **Estado:** aceptada
- **Fecha:** 2026-12-06
- **Tarea:** #25 (historia #8 · HT01)
- **Versión de Odoo:** Community 20.0, imagen `odoo:20.0-20261203`, PostgreSQL 17, base `gobernanza`

## Contexto

El prototipo necesita que el código propio (`src/odoo_client`, servidores MCP) opere sobre Odoo:
leer contactos y oportunidades, crear oportunidades, crear facturas en borrador y publicarlas.
Hay que decidir qué API externa usar en la versión fijada y comprobar que funciona con un
usuario técnico restringido (RS-AZ-01), sin secretos en el repositorio (RS-SEC-01).

El informe de arquitectura define al usuario técnico como una cuenta de servicio con permisos
mínimos, **sin eliminación ni administración**. La prohibición se aplica también en Odoo, no
solo en el gateway (defensa en profundidad).

## Alternativas consideradas

| API | Estado en Odoo 20 | Autenticación |
|---|---|---|
| **XML-RPC** (`/xmlrpc/2/...`) | Obsoleta: el código de la imagen avisa que está *deprecated* desde Odoo 19 y se eliminará en Odoo 22; cada llamada escribe una advertencia en el log | usuario + contraseña o API key en cada llamada |
| **JSON-RPC** (`/jsonrpc`) | Obsoleta, mismo aviso y mismo plazo | igual que XML-RPC |
| **JSON-2** (`POST /json/2/<modelo>/<método>`) | Actual, recomendada (`odoo/addons/rpc/controllers/json2.py`) | `Authorization: Bearer <API key>` |

## Decisión

1. **API: JSON-2 con API key.**
   - Petición: `POST /json/2/<modelo>/<método>` con los argumentos **por nombre** en un JSON
     (`ids`, `domain`, `fields`, `vals_list`, `vals`…) y `Content-Type: application/json`.
   - Cabeceras: `Authorization: Bearer <ODOO_API_KEY>` y `X-Odoo-Database: <ODOO_DB>`
     (Odoo corre con `--no-database-list`).
   - La key identifica al usuario: cada llamada se ejecuta con sus permisos.
   - Errores: JSON con `name` y `message`; `AccessError` → 403, `ValidationError`/`UserError` → 422,
     `MissingError` → 404, key inválida → 401.
2. **Usuario técnico `agente_api`** (rol *Usuario*, no administrador) con los grupos:
   - **Ventas: Usuario: todos los documentos** (`sales_team.group_sale_salesman_all_leads`). Se
     prefirió a "solo documentos propios" porque el agente debe consultar toda la cartera y,
     de todos modos, ninguno de los dos niveles permite eliminar.
   - **Contabilidad: Facturando** (`account.group_account_invoice`). Es obligatorio: `account.move._post`
     exige este grupo para publicar facturas, así que no se puede reemplazar por un grupo propio.
3. **Sin eliminación en facturas, apuntes ni pagos.** Por defecto, *Facturando* tiene `crud` sobre
   `account.move`, `account.move.line` y `account.payment`. En Odoo 20 los accesos (`ir.access`)
   con grupo son **permisos que se suman** y los sin grupo son **restricciones globales**. Se
   eligió **personalizar los accesos estándar** (opción B):
   - Los accesos estándar de *Facturando* sobre esos tres modelos se personalizaron: Odoo archiva
     el original y se editó una copia con `cru` (sin *Eliminar*).
   - Se agregaron permisos de solo *Eliminar* para **Contabilidad: Administrador**
     (`account.group_account_manager`), para que un humano con ese rol pueda borrar borradores.
   - Alternativas descartadas: (A) restricción global con dominio condicional por login, porque es
     frágil y difícil de revisar; (C) módulo propio versionado, porque las personalizaciones de
     Odoo están fuera del alcance de #8. Queda como mejora para que esta configuración sea
     reproducible desde el repositorio.
4. **API key** generada por el propio `agente_api` (Odoo la crea para el usuario con sesión
   iniciada), con alcance `rpc` y vencimiento. Se guarda solo en `.env` (`ODOO_API_KEY`), y
   `ODOO_USER=agente_api` documenta a quién pertenece.

## Verificación y resultados

`scripts/probar_api_odoo.py`, ejecutado el 2026-12-06 contra la base `gobernanza`:
**20/20 verificaciones correctas**, código de salida 0.

| Operación | Esperado | Resultado |
|---|---|---|
| Leer `res.partner` y `crm.lead` (`search_read`) | permitido | 200 |
| Crear cliente (`res.partner.create`, con RUT ficticio y tipo de contribuyente) | permitido | 200 |
| Crear oportunidad (`crm.lead.create`) | permitido | 200; `create_uid` = Agente API |
| Crear factura en borrador (`account.move.create`, `out_invoice`) | permitido | 200 |
| Publicar factura (`account.move.action_post`) | permitido | 200; `state = posted`, documento `FAC 000001` |
| Eliminar contacto (`res.partner.unlink`) | prohibido | 403 `AccessError` |
| Eliminar oportunidad (`crm.lead.unlink`) | prohibido | 403 `AccessError` |
| Eliminar factura en borrador (`account.move.unlink`) | prohibido | 403 `AccessError` (*) |
| Modificar ajustes (`res.config.settings.create`) | prohibido | 403 `AccessError` |
| Crear usuario (`res.users.create`) | prohibido | 403 `AccessError` |
| Modificar el usuario admin (`res.users.write`) | prohibido | 403 `AccessError` |

(*) `account.move.unlink` borra primero las líneas, así que el rechazo llegó por
`account.move.line`. La ausencia de *Eliminar* en `account.move` se verificó en la
configuración de accesos.

## Consecuencias

**Positivas**
- La API elegida no está obsoleta, y la autenticación con API key no expone la contraseña del usuario.
- Odoo mismo impide borrar, cambiar ajustes y administrar usuarios, aunque el gateway fallara.
- El script sirve como prueba de regresión: si un cambio en Odoo devuelve un permiso, falla.

**Negativas y riesgos**
- **Lectura de usuarios:** Odoo deja a todo usuario interno leer `res.users` (logins, nombres).
  No se puede quitar sin personalizar Odoo. El gateway debe bloquearlo (denegación por defecto) y
  no exponer herramientas sobre ese modelo.
- **Objetos personales:** como usuario interno, `agente_api` puede borrar objetos propios no
  comerciales (filtros guardados, actividades, eventos de calendario). Riesgo bajo, cubierto por
  el gateway.
- **La configuración vive en la base, no en git:** se pierde con `docker compose down -v` y cada
  integrante debe aplicarla a mano (ver «Cómo reproducir»). Una actualización del módulo `account`
  podría reactivar los accesos estándar; el script lo detectaría.
- **La API key vence** (máximo 90 días para usuarios regulares; la actual, 30). Hay que rotarla:
  generar una nueva, actualizar `.env` y revocar la anterior.
- Cada ejecución del script deja datos ficticios con el prefijo `[PRUEBA API]`. Las facturas
  publicadas no se pueden borrar.

## Diferencia con el informe de arquitectura

El informe (Sumativa 02) y la nota técnica de #8 mencionan la API externa como "RPC"
(XML-RPC/JSON-RPC). En Odoo 20 esas rutas están obsoletas; la API elegida es **JSON-2 con API
key**. Hay que corregirlo en el informe final.

## Cómo reproducir

Como `admin`, en http://localhost:8069:

1. **Ajustes → Usuarios y empresas → Usuarios → Nuevo:** nombre `Agente API`, login `agente_api`,
   rol *Usuario*, Ventas *Usuario: todos los documentos*, Contabilidad *Facturando*.
2. **⚙ Acción → Cambiar contraseña:** Odoo pide primero la contraseña del admin
   (control de identidad). Guarda la contraseña nueva en un gestor de contraseñas.
3. Activa el modo desarrollador (`/odoo?debug=1`) y entra a **Ajustes → Técnico → Seguridad →
   Derechos de acceso**.
   - Filtra por el grupo *Facturando*. En **All Journal Entries**, **All Journal Items** y
     **account.payment**: *Personalizar*, desmarca *Eliminar* y guarda.
   - Crea tres permisos nuevos con grupo *Contabilidad / Administrador* y solo *Eliminar*, sobre
     *Asiento contable*, *Apunte contable* y *Pago*.
4. En una ventana privada, entra como `agente_api` → **Mi perfil → Seguridad de la cuenta →
   Nueva clave API**. Copia la key en `ODOO_API_KEY` de `.env`.
5. Verifica:

   ```bash
   uv run python scripts/probar_api_odoo.py
   ```
