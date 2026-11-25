"""Flujos de la oficina (parte A) y permisos por grupo."""

import pytest
from django.contrib.auth.models import Group, User
from django.urls import reverse
from django.utils import timezone

from planta.models import Evento, TrabajoRevision
from planta.servicios import estado as est
from planta.servicios.jornada import cerrar_dia
from planta.servicios.trabajos import DatosOperacion, DatosTrabajo, crear_trabajo

pytestmark = pytest.mark.django_db


def _usuario(nombre, *grupos):
    usuario = User.objects.create_user(nombre, password="clave-de-prueba")
    for g in grupos:
        usuario.groups.add(Group.objects.get(name=g))
    return usuario


@pytest.fixture
def oficina(client):
    client.force_login(_usuario("ofi", "oficina_tecnica"))
    return client


@pytest.fixture
def supervisor(client):
    # Anular registros y cerrar el día ahora es parte de Oficina técnica.
    client.force_login(_usuario("sup", "oficina_tecnica"))
    return client


@pytest.fixture
def contabilidad(client):
    client.force_login(_usuario("conta", "contabilidad"))
    return client


def _post_trabajo(**extra):
    datos = {
        "plano": "X-1",
        "urgencia": "1",
        "ops-TOTAL_FORMS": "1",
        "ops-INITIAL_FORMS": "0",
        "ops-0-maquina_id": "",
        "ops-0-descripcion": "Tornear",
        "accion": "guardar",
    }
    datos.update(extra)
    return datos


# --- permisos ----------------------------------------------------------------
@pytest.mark.parametrize(
    "nombre", ["oficina:pendientes", "oficina:pedidos", "oficina:registros", "oficina:cierre"]
)
def test_anonimo_va_al_login(client, nombre):
    respuesta = client.get(reverse(nombre))
    assert respuesta.status_code == 302
    assert respuesta.url.startswith(reverse("login"))


def test_usuario_sin_grupo_no_entra(client):
    client.force_login(_usuario("sin_grupo"))
    assert client.get(reverse("oficina:pendientes")).status_code == 403


def test_oficina_tecnica_ve_todo(oficina, demo):
    for nombre in [
        "oficina:pendientes",
        "oficina:pedidos",
        "oficina:cotizaciones",
        "oficina:registros",
        "oficina:cierre",
        "oficina:trabajo_nuevo",
    ]:
        assert oficina.get(reverse(nombre)).status_code == 200, nombre


def test_contabilidad_solo_lee(contabilidad, demo):
    revision = crear_trabajo(DatosTrabajo(plano="C-1"), [DatosOperacion()], "ofi")
    for nombre, args in [
        ("oficina:pendientes", []),
        ("oficina:pedidos", []),
        ("oficina:registros", []),
        ("oficina:trabajo", [revision.trabajo_id]),
    ]:
        assert contabilidad.get(reverse(nombre, args=args)).status_code == 200, nombre
    for nombre, args in [
        ("oficina:trabajo_nuevo", []),
        ("oficina:trabajo_revisar", [revision.trabajo_id]),
        ("oficina:cierre", []),
    ]:
        assert contabilidad.get(reverse(nombre, args=args)).status_code == 403, nombre
    retirar = contabilidad.post(reverse("oficina:trabajo_retirar", args=[revision.trabajo_id]))
    assert retirar.status_code == 403
    # Sin botones de acción.
    pedidos = contabilidad.get(reverse("oficina:pedidos")).content.decode()
    assert "Preparar" not in pedidos
    detalle = contabilidad.get(reverse("oficina:trabajo", args=[revision.trabajo_id]))
    assert "Revisar" not in detalle.content.decode()
    assert "Retirar trabajo" not in detalle.content.decode()


def test_staff_ve_todo_y_el_admin(client, demo):
    from cuentas.roles import STAFF, asignar_rol

    usuario = User.objects.create_user("jefa", password="clave-de-prueba")
    asignar_rol(usuario, STAFF)
    client.force_login(usuario)
    assert client.get(reverse("oficina:cierre")).status_code == 200
    assert client.get(reverse("admin:index")).status_code == 200


# --- orígenes ----------------------------------------------------------------
def test_lista_de_pedidos_y_busqueda(oficina, demo):
    respuesta = oficina.get(reverse("oficina:pedidos"))
    assert b"EJ-220/A" in respuesta.content and b"PR 15-3" in respuesta.content
    filtrada = oficina.get(reverse("oficina:pedidos"), {"q": "3002"}, HTTP_HX_REQUEST="true")
    assert b"PR 15-3" in filtrada.content and b"EJ-220/A" not in filtrada.content
    assert b"<html" not in filtrada.content  # HTMX recibe solo la tabla


def test_pedidos_de_mas_de_un_anio_se_ocultan_por_defecto(oficina, demo):
    lista = oficina.get(reverse("oficina:pedidos")).content.decode()
    assert "OC-VIEJA" not in lista
    assert "Hay 1 pedido de más de un año" in lista and "todos=1" in lista

    todos = oficina.get(reverse("oficina:pedidos"), {"todos": "1"}).content.decode()
    assert "OC-VIEJA" in todos and "EJ-220/A" in todos
    assert 'name="todos" value="1"' in todos  # la búsqueda conserva el filtro
    assert "Ocultar los viejos" in todos

    # La búsqueda también respeta el filtro, y avisa si lo buscado quedó oculto.
    buscado = oficina.get(reverse("oficina:pedidos"), {"q": "2950"}).content.decode()
    assert "OC-VIEJA" not in buscado and "Hay 1 pedido" in buscado
    assert "q=2950&amp;todos=1" in buscado


def test_lista_de_cotizaciones(oficina, demo):
    respuesta = oficina.get(reverse("oficina:cotizaciones"))
    assert b"SEP-08" in respuesta.content
    assert b"2102" not in respuesta.content  # ya tiene pedido


# --- preparar desde un pedido ------------------------------------------------
def test_preparar_desde_pedido_precarga_la_ruta(oficina, demo):
    url = reverse("oficina:trabajo_nuevo") + "?origen=pedido&ref=3001-1"
    respuesta = oficina.get(url)
    assert respuesta.status_code == 200
    formset = respuesta.context["formset"]
    assert [f.initial["maquina_id"] for f in formset.forms] == [101, 103, 107]
    assert respuesta.context["form"].initial["cantidad"] == 30  # 40 pedidos - 10 entregados


def test_enviar_pedido_a_pendientes(oficina, demo):
    url = reverse("oficina:trabajo_nuevo") + "?origen=pedido&ref=3002-1"
    datos = {
        "plano": "PR 15-3",
        "cantidad": "1000",
        "urgencia": "3",
        "fecha_entrega_estimada": "2026-12-01",
        "ops-TOTAL_FORMS": "2",
        "ops-INITIAL_FORMS": "0",
        "ops-0-maquina_id": "104",
        "ops-0-descripcion": "Cortar y tornear",
        "ops-1-maquina_id": "106",
        "ops-1-descripcion": "Laminar rosca",
        "ops-1-observaciones": "Usar rodillos nuevos",
        "accion": "guardar",
    }
    respuesta = oficina.post(url, datos)
    assert respuesta.status_code == 302
    revision = TrabajoRevision.objects.get()
    assert revision.origen == "pedido" and revision.origen_ref == "3002-1"
    assert revision.pedido_id == 3002 and revision.cliente_id == 2
    assert revision.creado_por == "ofi"
    assert revision.operaciones.count() == 2

    # El renglón queda marcado y no se puede preparar dos veces.
    pedidos = oficina.get(reverse("oficina:pedidos"))
    assert "En pendientes" in pedidos.content.decode()
    otra_vez = oficina.get(url)
    assert otra_vez.status_code == 302
    assert otra_vez.url == reverse("oficina:trabajo", args=[revision.trabajo_id])


def test_agregar_operacion_no_guarda(oficina):
    url = reverse("oficina:trabajo_nuevo") + "?origen=manual"
    respuesta = oficina.post(url, _post_trabajo(accion="agregar"), HTTP_HX_REQUEST="true")
    assert respuesta.status_code == 200
    assert len(respuesta.context["formset"].forms) == 2
    assert not TrabajoRevision.objects.exists()


def test_trabajo_manual_sin_operaciones_da_error(oficina):
    url = reverse("oficina:trabajo_nuevo") + "?origen=manual"
    respuesta = oficina.post(url, _post_trabajo(**{"ops-0-descripcion": ""}))
    assert respuesta.status_code == 200
    assert "al menos una operación" in respuesta.content.decode()


def test_origen_inexistente_da_404(oficina, demo):
    url = reverse("oficina:trabajo_nuevo") + "?origen=pedido&ref=no-existe"
    assert oficina.get(url).status_code == 404


# --- detalle, revisión y retiro ----------------------------------------------
@pytest.fixture
def trabajo():
    return crear_trabajo(
        DatosTrabajo(plano="BJ-100", cliente_nombre="Cliente manual"),
        [
            DatosOperacion(maquina_id=102, descripcion="Tornear"),
            DatosOperacion(descripcion="Lavar"),
        ],
        "ofi",
    )


def test_detalle_del_trabajo(oficina, trabajo):
    respuesta = oficina.get(reverse("oficina:trabajo", args=[trabajo.trabajo_id]))
    assert respuesta.status_code == 200
    assert "0 de 2 terminadas" in respuesta.content.decode()


def test_revisar_crea_revision_y_conserva_operaciones(oficina, trabajo):
    op1, op2 = trabajo.operaciones.order_by("operacion_nro")
    url = reverse("oficina:trabajo_revisar", args=[trabajo.trabajo_id])
    datos = {
        "plano": "BJ-100",
        "urgencia": "2",
        "revision_base": "1",
        "ops-TOTAL_FORMS": "2",
        "ops-INITIAL_FORMS": "2",
        "ops-0-operacion_id": str(op1.operacion_id),
        "ops-0-maquina_id": "102",
        "ops-0-descripcion": "Tornear",
        "ops-1-operacion_id": str(op2.operacion_id),
        "ops-1-descripcion": "Lavar",
        "ops-1-DELETE": "on",
        "accion": "guardar",
    }
    assert oficina.post(url, datos).status_code == 302
    vigente = est.estado_trabajo(trabajo.trabajo_id)
    assert vigente.revision.revision == 2 and vigente.revision.urgencia == 2
    assert [o.operacion.operacion_id for o in vigente.operaciones] == [op1.operacion_id]


def test_revision_desactualizada_muestra_error(oficina, trabajo):
    (op1, op2) = trabajo.operaciones.order_by("operacion_nro")
    url = reverse("oficina:trabajo_revisar", args=[trabajo.trabajo_id])
    base = {
        "plano": "BJ-100",
        "urgencia": "1",
        "ops-TOTAL_FORMS": "1",
        "ops-INITIAL_FORMS": "1",
        "ops-0-operacion_id": str(op1.operacion_id),
        "ops-0-descripcion": "Tornear",
        "accion": "guardar",
    }
    # op2 se quita en ambos envíos; el segundo parte de la revisión 1, ya superada.
    assert oficina.post(url, {**base, "revision_base": "1"}).status_code == 302
    respuesta = oficina.post(url, {**base, "revision_base": "1"})
    assert respuesta.status_code == 200
    assert "Otra persona" in respuesta.content.decode()
    assert op2  # usado


def test_retirar_trabajo(oficina, trabajo):
    url = reverse("oficina:trabajo_retirar", args=[trabajo.trabajo_id])
    assert oficina.post(url, {"motivo": "Canceló el cliente"}).status_code == 302
    assert est.estado_trabajo(trabajo.trabajo_id).estado == est.RETIRADO
    lista = oficina.get(reverse("oficina:pendientes"))
    assert "BJ-100" not in lista.content.decode()
    retirados = oficina.get(reverse("oficina:pendientes"), {"estado": "retirado"})
    assert "BJ-100" in retirados.content.decode()


def test_retirar_exige_post(oficina, trabajo):
    url = reverse("oficina:trabajo_retirar", args=[trabajo.trabajo_id])
    assert oficina.get(url).status_code == 405


# --- registros, anulación y cierre -------------------------------------------
@pytest.fixture
def evento(trabajo, operario):
    op = trabajo.operaciones.order_by("operacion_nro").first()
    return Evento.objects.create(
        tipo="empezado",
        trabajo_id=trabajo.trabajo_id,
        operacion_id=op.operacion_id,
        maquina_id=op.maquina_id,
        operario=operario,
        ocurrido_en=timezone.now(),
        dispositivo="kiosco",
    )


def test_registros_y_anulacion(oficina, evento):
    respuesta = oficina.get(reverse("oficina:registros"))
    assert "Operario de prueba" in respuesta.content.decode()
    url = reverse("oficina:evento_anular", args=[evento.evento_id])
    assert oficina.post(url, {"motivo": "Equivocado"}).status_code == 302
    anulacion = Evento.objects.get(tipo="anulacion")
    assert anulacion.anula_evento_id == evento.evento_id
    assert anulacion.registrado_por == "ofi"
    assert anulacion.observaciones == "Equivocado"


def test_anular_no_redirige_afuera(oficina, evento):
    url = reverse("oficina:evento_anular", args=[evento.evento_id])
    respuesta = oficina.post(url, {"volver": "https://sitio-malicioso.example/"})
    assert respuesta.url == reverse("oficina:registros")


def test_no_se_anula_en_dia_cerrado(oficina, evento):
    cerrar_dia(timezone.localdate(), "sup")
    url = reverse("oficina:evento_anular", args=[evento.evento_id])
    oficina.post(url, {"motivo": "x"})
    assert not Evento.objects.filter(tipo="anulacion").exists()


def test_supervisor_cierra_y_reabre(supervisor):
    hoy = timezone.localdate().isoformat()
    url = reverse("oficina:cierre")
    assert supervisor.post(url, {"fecha": hoy, "accion": "cerrar"}).status_code == 302
    pagina = supervisor.get(url, {"fecha": hoy})
    assert pagina.context["resumen"].cerrado
    supervisor.post(url, {"fecha": hoy, "accion": "reabrir", "observaciones": "corrección"})
    assert not supervisor.get(url, {"fecha": hoy}).context["resumen"].cerrado


# --- notas ---------------------------------------------------------------------
def test_oficina_escribe_y_responde_notas(oficina):
    from planta.models import Nota

    revision = crear_trabajo(DatosTrabajo(plano="N-2"), [DatosOperacion(descripcion="Fresar")], "x")
    url = reverse("oficina:nota_nueva", args=[revision.trabajo_id])
    op = revision.operaciones.get()
    oficina.post(
        url, {"tipo": "pregunta", "texto": "¿Cuántas faltan?", "operacion_id": op.operacion_id}
    )
    pregunta = Nota.objects.get()
    assert pregunta.autor == "ofi" and pregunta.usuario_id is not None
    lista = oficina.get(reverse("oficina:pendientes")).content.decode()
    assert "1 pregunta" in lista
    oficina.post(url, {"responde_a": pregunta.nota_id, "texto": "Quedan 10"})
    detalle = oficina.get(reverse("oficina:trabajo", args=[revision.trabajo_id])).content.decode()
    assert "¿Cuántas faltan?" in detalle and "Quedan 10" in detalle and "Op. 1" in detalle
    assert "1 pregunta" not in oficina.get(reverse("oficina:pendientes")).content.decode()


def test_contabilidad_lee_notas_pero_no_escribe(contabilidad):
    from planta.models import Nota
    from planta.servicios.notas import crear_nota

    revision = crear_trabajo(DatosTrabajo(plano="N-3"), [DatosOperacion()], "x")
    crear_nota(trabajo_id=revision.trabajo_id, tipo="observacion", texto="Ojo", autor="Ana")
    detalle = contabilidad.get(reverse("oficina:trabajo", args=[revision.trabajo_id]))
    assert "Ojo" in detalle.content.decode() and "Agregar nota" not in detalle.content.decode()
    url = reverse("oficina:nota_nueva", args=[revision.trabajo_id])
    assert contabilidad.post(url, {"tipo": "observacion", "texto": "x"}).status_code == 403
    assert Nota.objects.count() == 1


# --- regresión: descripciones largas de FoxPro --------------------------------
def test_enviar_cotizacion_con_descripcion_larga_de_foxpro(oficina, demo):
    # Las hojas de ruta reales tienen descripciones de 300 a 700 caracteres.
    larga = "Tornear exterior según plano, " * 25
    url = reverse("oficina:trabajo_nuevo") + "?origen=cotizacion&ref=2101-1"
    datos = _post_trabajo(plano="SEP-08", **{"ops-0-descripcion": larga})
    respuesta = oficina.post(url, datos)
    assert respuesta.status_code == 302
    revision = TrabajoRevision.objects.get()
    assert revision.origen == "cotizacion" and revision.cotizacion_id == 2101
    assert revision.operaciones.get().descripcion == larga.strip()


def test_formulario_invalido_avisa_arriba(oficina, demo):
    url = reverse("oficina:trabajo_nuevo") + "?origen=manual"
    respuesta = oficina.post(url, _post_trabajo(plano=""))
    assert respuesta.status_code == 200
    assert "No se pudo guardar: revisá los campos marcados" in respuesta.content.decode()
    assert not TrabajoRevision.objects.exists()


# --- importes y clientes ---------------------------------------------------------
def test_cotizaciones_muestran_los_importes_de_foxpro(oficina, demo):
    html = oficina.get(reverse("oficina:cotizaciones")).content.decode()
    # SEP-08: 300 piezas a $ 310 (costo MP 120, MO 85) -> importe $ 93.000
    assert "Precio unit." in html and "$ 310,00" in html and "$ 93.000,00" in html
    assert "$ 120,00" in html and "$ 85,00" in html
    preparar = oficina.get(reverse("oficina:trabajo_nuevo") + "?origen=cotizacion&ref=2101-1")
    assert "$ 310,00 por pieza" in preparar.content.decode()


def test_sin_permiso_de_importes_no_se_ve_plata(client, demo):
    from django.contrib.auth.models import Permission

    usuario = _usuario("mira", "contabilidad")
    usuario.user_permissions.add(Permission.objects.get(codename="ver_trabajos"))
    usuario.groups.clear()
    client.force_login(usuario)
    html = client.get(reverse("oficina:cotizaciones")).content.decode()
    assert "SEP-08" in html and "Precio unit." not in html and "$" not in html


def test_contabilidad_ve_importes(contabilidad, demo):
    assert "$ 93.000,00" in contabilidad.get(reverse("oficina:cotizaciones")).content.decode()


def test_clientes_con_algo_abierto_y_detalle(oficina, demo):
    crear_trabajo(
        DatosTrabajo(plano="BJ-100", cliente_id=3, cliente_nombre="Agromáquinas Pampa SA"),
        [DatosOperacion()],
        "ofi",
    )
    lista = oficina.get(reverse("oficina:clientes")).content.decode()
    assert "Metalúrgica Andina SA" in lista and "Hidráulica del Litoral SRL" in lista
    todos = oficina.get(reverse("oficina:clientes"), {"todos": "1"}).content.decode()
    assert "Bombas Patagónicas SA" in todos
    buscado = oficina.get(reverse("oficina:clientes"), {"q": "30-00000002"}).content.decode()
    assert "Hidráulica del Litoral SRL" in buscado and "Metalúrgica" not in buscado

    detalle = oficina.get(reverse("oficina:cliente", args=[2])).content.decode()
    assert "Hidráulica del Litoral SRL" in detalle and "PR 15-3" in detalle  # pedido 3002
    assert "SEP-08" in detalle  # cotización 2101 en espera
    pampa = oficina.get(reverse("oficina:cliente", args=[3])).content.decode()
    assert "MZ-500 REV2" in pampa and "BJ-100" in pampa  # pedido y trabajo en planta
    assert oficina.get(reverse("oficina:cliente", args=[999])).status_code == 404


def test_montos_en_formato_argentino_aunque_el_navegador_pida_otro_idioma(oficina, demo):
    for idioma in ("es", "en-US,en;q=0.9"):
        html = oficina.get(reverse("oficina:cotizaciones"), HTTP_ACCEPT_LANGUAGE=idioma)
        assert "$ 93.000,00" in html.content.decode(), idioma


# --- posible duplicado: cotización que después llega como pedido ------------------------
def _trabajo_desde_cotizacion(plano="BJ-100", cliente_id=2):
    from planta.models import CotizacionSinPedido

    cot = CotizacionSinPedido.objects.get(cotizacion_id=2101, plano=plano)
    return crear_trabajo(
        DatosTrabajo(
            plano=cot.plano,
            origen=TrabajoRevision.Origen.COTIZACION,
            origen_ref=cot.pk,
            cotizacion_id=cot.cotizacion_id,
            cliente_id=cliente_id,
            cliente_nombre=cot.cliente,
        ),
        [DatosOperacion(maquina_id=102, descripcion="Tornear")],
        "ofi",
    )


def test_pedido_de_una_pieza_ya_en_planta_avisa(oficina, demo):
    from planta.models import PedidoPendiente

    rev = _trabajo_desde_cotizacion()
    pedido = PedidoPendiente.objects.get(pedido_id=2950)  # cliente 2, BJ-100
    lista = oficina.get(reverse("oficina:pedidos") + "?todos=1").content.decode()
    assert "¿Ya en planta?" in lista and str(rev.trabajo_id) in lista
    otro_cliente = PedidoPendiente.objects.get(pedido_id=3001, plano="BJ-100")  # cliente 1
    preparar = oficina.get(
        reverse("oficina:trabajo_nuevo") + f"?origen=pedido&ref={pedido.pk}"
    ).content.decode()
    assert "ya hay un trabajo activo de <strong>BJ-100</strong>" in preparar
    preparar_otro = oficina.get(
        reverse("oficina:trabajo_nuevo") + f"?origen=pedido&ref={otro_cliente.pk}"
    ).content.decode()
    assert "ya hay un trabajo activo" not in preparar_otro


def test_pedido_cargado_en_el_trabajo_de_la_cotizacion_cuenta_como_en_pendientes(oficina, demo):
    from planta.models import PedidoPendiente
    from planta.servicios.trabajos import revisar_trabajo

    rev = _trabajo_desde_cotizacion()
    op = rev.operaciones.get()
    revisar_trabajo(
        rev.trabajo_id,
        DatosTrabajo(plano="BJ-100", cliente_id=2, pedido_id=2950),
        [DatosOperacion(maquina_id=102, descripcion="Tornear", operacion_id=op.operacion_id)],
        "ofi",
    )
    pedido = PedidoPendiente.objects.get(pedido_id=2950)
    lista = oficina.get(reverse("oficina:pedidos") + "?todos=1").content.decode()
    assert "¿Ya en planta?" not in lista
    respuesta = oficina.get(reverse("oficina:trabajo_nuevo") + f"?origen=pedido&ref={pedido.pk}")
    assert respuesta.status_code == 302
    assert respuesta.url == reverse("oficina:trabajo", args=[rev.trabajo_id])
