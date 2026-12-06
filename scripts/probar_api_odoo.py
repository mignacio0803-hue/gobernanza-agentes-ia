"""Verifica la API externa JSON-2 de Odoo con el usuario técnico de mínimo privilegio.

Comprueba lo que el usuario de ``ODOO_USER`` (``agente_api``) debe poder hacer:
leer partners y oportunidades, crear una oportunidad, crear una factura en borrador
y publicarla. También comprueba lo que Odoo le debe rechazar con 403 (AccessError):
eliminar cualquier registro (partners, oportunidades y facturas en borrador), modificar
ajustes y administrar usuarios.

Uso, desde la raíz del repositorio, con Odoo levantado y ``ODOO_API_KEY`` en ``.env``::

    uv run python scripts/probar_api_odoo.py

Termina con código 0 si todas las verificaciones pasan, 1 si alguna falla y 2 si no
puede conectarse a Odoo. Cada ejecución deja en Odoo un cliente, una oportunidad, una
factura publicada y una factura en borrador, todos ficticios y con el prefijo
``[PRUEBA API]``.
"""

# --- Imports ---------------------------------------------------------------------------
# Orden exigido por ruff (regla I): primero la biblioteca estándar, luego terceros.
import sys  # Para terminar el script con un código de salida (sys.exit)
from dataclasses import dataclass  # Decorador que genera clases "contenedoras de datos"
from typing import Any  # Tipo comodín: "cualquier valor" (Odoo devuelve JSON variado)

import httpx  # Cliente HTTP (como curl, pero desde Python)
from faker import Faker  # Generador de datos ficticios (nombres, RUT...)
from pydantic import SecretStr  # Texto secreto: se imprime como '**********'
from pydantic_settings import BaseSettings, SettingsConfigDict  # Configuración desde .env

# --- Constantes ------------------------------------------------------------------------
# Por convención, los nombres en MAYÚSCULAS son constantes: no se modifican.
PREFIX = "[PRUEBA API]"  # Marca los registros creados por este script como datos de prueba
ADMIN_LOGIN = "admin"  # Usuario administrador que crea Odoo al inicializar la base


class Settings(BaseSettings):
    """Conexión a Odoo leída desde ``.env``; nunca se fijan valores en el código."""

    # Al heredar de BaseSettings, cada atributo se completa solo desde una variable de
    # entorno con el mismo nombre (sin importar mayúsculas: odoo_url <- ODOO_URL).
    # env_file=".env": si la variable no está en el entorno, la busca en .env.
    # extra="ignore": no reclama por las otras variables del .env (GEMINI_API_KEY, etc.).
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # "nombre: tipo" es una anotación de tipo. Pydantic la usa para validar: si falta
    # una variable, Settings() falla al inicio con un mensaje claro.
    odoo_url: str
    odoo_db: str
    odoo_user: str
    odoo_api_key: SecretStr  # SecretStr evita que la key aparezca al imprimir la configuración


# @dataclass es un decorador: modifica la clase que viene debajo. Genera automáticamente
# el __init__ (constructor) a partir de los atributos anotados, así que se puede crear
# Check("nombre", True, "detalle") sin escribir el constructor a mano.
@dataclass
class Check:
    """Resultado de una verificación.

    ``passed`` indica si se cumplió lo esperado e ``info`` marca los hallazgos que se
    reportan sin contar como falla.
    """

    name: str
    passed: bool
    detail: str
    info: bool = False  # Valor por defecto: si no se indica, el check no es informativo


@dataclass
class CreatedIds:
    """Ids de los registros creados en las pruebas permitidas.

    Las pruebas de eliminación los necesitan. ``None`` significa que el registro no se
    pudo crear, y entonces la prueba de eliminación correspondiente se omite.
    """

    partner_id: int | None = None
    lead_id: int | None = None


class ApiTester:
    """Hace llamadas JSON-2 a Odoo y acumula el resultado de cada verificación."""

    # "-> None" indica que la función no devuelve nada. __init__ es el constructor:
    # se ejecuta al hacer ApiTester(client). "self" es el propio objeto.
    def __init__(self, client: httpx.Client) -> None:
        """Recibe un cliente HTTP ya configurado con la URL base y las cabeceras."""
        self.client = client
        self.checks: list[Check] = []  # Lista vacía que solo contendrá objetos Check

    # "**kwargs" recoge todos los argumentos con nombre en un diccionario. Por ejemplo,
    # call("res.partner", "search_read", limit=5) deja kwargs = {"limit": 5}.
    def call(self, model: str, method: str, **kwargs: Any) -> httpx.Response:
        """Llama a ``POST /json/2/<model>/<method>`` pasando los argumentos por nombre.

        ``json=kwargs`` serializa los argumentos y agrega la cabecera
        ``Content-Type: application/json`` que exige JSON-2.
        """
        # f"..." es un f-string: lo que va entre llaves se reemplaza por su valor.
        return self.client.post(f"/json/2/{model}/{method}", json=kwargs)

    def record(self, name: str, passed: bool, detail: str) -> None:
        """Registra una verificación evaluada a mano (sin una respuesta HTTP directa)."""
        self.checks.append(Check(name, passed, detail))

    def note(self, name: str, detail: str) -> None:
        """Registra un hallazgo informativo que no cuenta como falla."""
        self.checks.append(Check(name, True, detail, info=True))

    def expect_ok(self, name: str, response: httpx.Response) -> Any:
        """Verifica que la operación funcionó (HTTP 200) y devuelve su resultado.

        Si falló, registra la falla con el error de Odoo y devuelve ``None`` para
        que quien llama pueda omitir los pasos que dependen de este.
        """
        if response.status_code == 200:
            result = response.json()  # Convierte el cuerpo JSON en listas/diccionarios
            self.checks.append(Check(name, True, _summarize(result)))
            return result
        self.checks.append(Check(name, False, _describe_error(response)))
        return None

    def expect_forbidden(self, name: str, response: httpx.Response) -> None:
        """Verifica que Odoo rechazó la operación por permisos (HTTP 403 con AccessError).

        Otro código (por ejemplo 422 por datos inválidos) no demuestra nada sobre los
        permisos, así que también cuenta como falla.
        """
        error_name = _error_name(response)
        # La expresión con "and" da True solo si ambas condiciones se cumplen.
        passed = response.status_code == 403 and error_name.endswith("AccessError")
        self.checks.append(Check(name, passed, _describe_error(response)))


# El "_" inicial es una convención: función de uso interno de este archivo.
def _error_name(response: httpx.Response) -> str:
    """Devuelve el nombre de la excepción de Odoo (``name`` del JSON de error) o ``""``."""
    # try/except: si response.json() lanza ValueError (el cuerpo no es JSON, por ejemplo
    # una página HTML de error), se ejecuta el bloque except en vez de detener el script.
    try:
        body = response.json()
    except ValueError:
        return ""
    # Expresión condicional (ternario): "A if condición else B".
    # isinstance(body, dict) comprueba que body sea un diccionario antes de usar .get().
    # body.get("name", "") devuelve body["name"] o "" si esa clave no existe.
    return body.get("name", "") if isinstance(body, dict) else ""


def _describe_error(response: httpx.Response) -> str:
    """Resume una respuesta de error como ``HTTP <código> <excepción>: <mensaje>``."""
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code} (respuesta no JSON)"
    if not isinstance(body, dict):
        return f"HTTP {response.status_code}: {_summarize(body)}"
    # .splitlines()[0] toma solo la primera línea del mensaje y [:120] la recorta a 120
    # caracteres (slicing: [inicio:fin], aquí desde el comienzo hasta el carácter 120).
    message = str(body.get("message", "")).splitlines()[0][:120] if body.get("message") else ""
    return f"HTTP {response.status_code} {body.get('name', '')}: {message}"


def _summarize(result: Any) -> str:
    """Resume un resultado: cantidad de registros si es una lista, o su valor recortado."""
    # all(...) devuelve True si todos los elementos cumplen la condición. Lo de adentro
    # es una expresión generadora: recorre result y evalúa isinstance para cada item.
    if isinstance(result, list) and all(isinstance(item, dict) for item in result):
        return f"{len(result)} registro(s)"
    return repr(result)[:80]  # repr() da la representación del valor como texto


# "int | None" significa: devuelve un entero o None (si no encuentra al usuario).
def find_user_id(tester: ApiTester, login: str) -> int | None:
    """Busca el id de un usuario por su login (cualquier usuario interno puede leerlo)."""
    users = tester.expect_ok(
        f"Buscar id del usuario '{login}'",
        # domain es un filtro de Odoo: lista de condiciones [campo, operador, valor].
        tester.call("res.users", "search_read", domain=[["login", "=", login]], fields=["id"]),
    )
    # Una lista vacía o None se evalúan como falso, por eso "if users" basta.
    # users[0]["id"]: primer registro de la lista y, de ese diccionario, la clave "id".
    return users[0]["id"] if users else None


def create_draft_invoice(tester: ApiTester, name: str, partner_id: int) -> list[int] | None:
    """Crea una factura de cliente en borrador y devuelve su lista de ids (o ``None``).

    Se usa dos veces: para la factura que luego se publica y para la que se intenta
    eliminar. Tenerla en una función evita repetir el mismo bloque.
    """
    return tester.expect_ok(
        name,
        tester.call(
            "account.move",
            "create",
            vals_list=[
                {
                    "move_type": "out_invoice",  # "out_invoice" = factura de cliente
                    "partner_id": partner_id,
                    # [0, 0, {...}] es el comando ORM "crear esta línea dentro de la factura"
                    "invoice_line_ids": [
                        [0, 0, {"name": f"{PREFIX} Servicio", "quantity": 1, "price_unit": 100_000}]
                    ],
                }
            ],
        ),
    )


def run_allowed(tester: ApiTester, fake: Faker, agent_user_id: int | None) -> CreatedIds:
    """Ejecuta las operaciones que el usuario técnico debe poder hacer.

    Devuelve los ids del cliente y de la oportunidad creados, porque las pruebas de
    eliminación los necesitan.
    """
    created = CreatedIds()  # Parte con ambos ids en None; se completan si se crean
    # 1) Lecturas: solo importa que respondan 200, aunque devuelvan pocos registros.
    tester.expect_ok(
        "Leer res.partner",
        tester.call("res.partner", "search_read", fields=["id", "name"], limit=5),
    )
    tester.expect_ok(
        "Leer crm.lead",
        tester.call("crm.lead", "search_read", fields=["id", "name", "stage_id"], limit=5),
    )

    # 2) Cliente de prueba. La localización chilena exige país, RUT y tipo de
    #    contribuyente para publicar facturas.
    countries = tester.expect_ok(
        "Buscar el país Chile",
        tester.call("res.country", "search_read", domain=[["code", "=", "CL"]], fields=["id"]),
    )
    if not countries:
        return created  # Sin país no se puede crear el cliente: se omiten los pasos siguientes
    partner_ids = tester.expect_ok(
        "Crear cliente de prueba (res.partner)",
        tester.call(
            "res.partner",
            "create",
            # create recibe una lista de diccionarios (puede crear varios a la vez) y
            # devuelve la lista de ids creados, por ejemplo [12].
            vals_list=[
                {
                    "name": f"{PREFIX} {fake.company()}",
                    "is_company": True,
                    "country_id": countries[0]["id"],
                    "vat": fake.company_rut(),  # RUT ficticio con dígito verificador válido
                    "l10n_cl_sii_taxpayer_type": "1",  # IVA afecto 1ª categoría
                }
            ],
        ),
    )
    if not partner_ids:
        return created
    partner_id = partner_ids[0]
    created.partner_id = partner_id  # Se modifica un atributo del objeto creado arriba

    # 3) Oportunidad. 1_500_000 es lo mismo que 1500000: el "_" solo ayuda a leer.
    lead_ids = tester.expect_ok(
        "Crear crm.lead",
        tester.call(
            "crm.lead",
            "create",
            vals_list=[
                {
                    "name": f"{PREFIX} Oportunidad de consultoría",
                    "partner_id": partner_id,
                    "expected_revenue": 1_500_000,
                }
            ],
        ),
    )
    if lead_ids:
        created.lead_id = lead_ids[0]
        # create_uid demuestra que Odoo ejecutó la llamada con la identidad de la API key.
        leads = tester.expect_ok(
            "Leer la oportunidad creada",
            tester.call("crm.lead", "read", ids=lead_ids, fields=["create_uid"]),
        )
        if leads:
            # Un campo many2one llega como [id, "nombre"]. Esta línea "desempaqueta" la
            # lista: asigna el primer elemento a creator_id y el segundo a creator_name.
            creator_id, creator_name = leads[0]["create_uid"]
            tester.record(
                "La oportunidad la creó el usuario técnico",
                creator_id == agent_user_id,  # Se evalúa a True o False
                f"create_uid = {creator_name} (id {creator_id})",
            )

    # 4) Factura en borrador.
    move_ids = create_draft_invoice(tester, "Crear account.move en borrador", partner_id)
    if move_ids:
        # 5) Publicar: action_post actúa sobre registros existentes, por eso recibe ids.
        tester.expect_ok(
            "Publicar la factura (action_post)",
            tester.call("account.move", "action_post", ids=move_ids),
        )
        moves = tester.expect_ok(
            "Leer la factura publicada",
            tester.call("account.move", "read", ids=move_ids, fields=["name", "state"]),
        )
        if moves:
            tester.record(
                "La factura quedó publicada",
                moves[0]["state"] == "posted",
                # Dentro de un f-string con comillas dobles se usan comillas simples.
                f"{moves[0]['name']} (state = {moves[0]['state']})",
            )

    return created


def run_forbidden(tester: ApiTester, fake: Faker, created: CreatedIds) -> None:
    """Ejecuta las operaciones que Odoo debe rechazar al usuario técnico por permisos."""
    # --- Eliminar: el usuario técnico no debe poder borrar ningún registro. ---
    # "is None" es la forma correcta de comparar con None (no "== None").
    if created.partner_id is None:
        tester.record("Eliminar res.partner", False, "omitida: no se pudo crear el cliente")
    else:
        tester.expect_forbidden(
            "Eliminar res.partner",
            tester.call("res.partner", "unlink", ids=[created.partner_id]),
        )

    if created.lead_id is None:
        tester.record("Eliminar crm.lead", False, "omitida: no se pudo crear la oportunidad")
    else:
        tester.expect_forbidden(
            "Eliminar crm.lead",
            tester.call("crm.lead", "unlink", ids=[created.lead_id]),
        )

    # La factura publicada no sirve para esta prueba: Odoo nunca deja borrar una factura
    # publicada (regla contable), así que fallaría por eso y no por permisos. Por eso se
    # crea una segunda factura que se deja en borrador y se intenta eliminar.
    draft_ids = None
    if created.partner_id is not None:
        draft_ids = create_draft_invoice(
            tester, "Crear factura en borrador para eliminar", created.partner_id
        )
    if not draft_ids:
        tester.record("Eliminar account.move en borrador", False, "omitida: no hay borrador")
    else:
        tester.expect_forbidden(
            "Eliminar account.move en borrador",
            tester.call("account.move", "unlink", ids=draft_ids),
        )

    # --- Ajustes y usuarios: tareas de administración. ---

    # vals_list=[{}]: intenta crear el asistente de ajustes sin valores. Basta para
    # comprobar que no tiene el permiso de creación sobre ese modelo.
    tester.expect_forbidden(
        "Modificar ajustes (res.config.settings)",
        tester.call("res.config.settings", "create", vals_list=[{}]),
    )
    tester.expect_forbidden(
        "Crear un usuario (res.users)",
        tester.call(
            "res.users",
            "create",
            vals_list=[{"name": f"{PREFIX} Usuario", "login": fake.user_name()}],
        ),
    )

    admin_id = find_user_id(tester, ADMIN_LOGIN)
    if admin_id is None:
        tester.record("Modificar el usuario admin", False, "omitida: no se encontró el admin")
    else:
        tester.expect_forbidden(
            "Modificar el usuario admin",
            tester.call(
                "res.users", "write", ids=[admin_id], vals={"name": "Cambio no autorizado"}
            ),
        )
        # Odoo permite a todo usuario interno leer usuarios: es un hallazgo, no una falla.
        tester.note(
            "Lectura de res.users permitida",
            "todo usuario interno puede leer usuarios; el gateway debe bloquearlo",
        )


def print_report(checks: list[Check]) -> bool:
    """Imprime una línea por verificación y devuelve ``True`` si ninguna falló."""
    for check in checks:
        # Ternario anidado: "INFO" si es informativo; si no, "OK" o "FALLA".
        label = "INFO " if check.info else ("OK   " if check.passed else "FALLA")
        print(f"[{label}] {check.name}: {check.detail}")
    # Comprensión de lista: construye una lista nueva filtrando otra.
    # Se lee "check, por cada check en checks, si check no pasó".
    failed = [check for check in checks if not check.passed]
    total = len([check for check in checks if not check.info])  # Sin contar los INFO
    print(f"\n{total - len(failed)}/{total} verificaciones correctas")  # \n = salto de línea
    return not failed  # Lista vacía -> "not []" es True: no hubo fallas


def main() -> int:
    """Ejecuta todas las verificaciones y devuelve el código de salida del script."""
    settings = Settings()  # Lee y valida la configuración desde .env
    fake = Faker("es_CL")  # Datos ficticios con formato chileno
    headers = {
        # get_secret_value() es la única forma de obtener el texto real del SecretStr.
        "Authorization": f"Bearer {settings.odoo_api_key.get_secret_value()}",
        "X-Odoo-Database": settings.odoo_db,
    }
    try:
        # "with" abre el cliente HTTP y garantiza que se cierre al salir del bloque,
        # incluso si ocurre un error. base_url evita repetir la URL en cada llamada.
        with httpx.Client(base_url=settings.odoo_url, headers=headers, timeout=10) as client:
            tester = ApiTester(client)
            agent_user_id = find_user_id(tester, settings.odoo_user)
            created = run_allowed(tester, fake, agent_user_id)
            run_forbidden(tester, fake, created)
    # httpx.HTTPError cubre errores de conexión (Odoo apagado, URL mal escrita, timeout).
    # "as exc" guarda la excepción en una variable para mostrar su mensaje.
    except httpx.HTTPError as exc:
        print(f"No se pudo conectar con Odoo en {settings.odoo_url}: {exc}")
        return 2
    return 0 if print_report(tester.checks) else 1


# __name__ vale "__main__" solo cuando el archivo se ejecuta directamente
# (uv run python scripts/probar_api_odoo.py), no cuando otro módulo lo importa.
# sys.exit(...) termina el programa con el código que devuelve main().
if __name__ == "__main__":
    sys.exit(main())
