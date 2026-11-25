"""Parte A: la oficina prepara la lista de pendientes y controla la jornada."""

from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import user_passes_test
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from cuentas import prueba
from planta.models import (
    Cliente,
    CotizacionSinPedido,
    Evento,
    Nota,
    PedidoPendiente,
    TrabajoRevision,
)
from planta.servicios import ReglaDeNegocioError
from planta.servicios import estado as est
from planta.servicios import notas as notas_srv
from planta.servicios.jornada import (
    anular_evento,
    cerrar_dia,
    eventos_del_dia,
    reabrir_dia,
    resumen_dia,
)
from planta.servicios.trabajos import (
    DatosOperacion,
    DatosTrabajo,
    crear_trabajo,
    retirar_trabajo,
    revisar_trabajo,
    ruta_sugerida,
    trabajo_activo_para,
)

from .forms import MotivoForm, OperacionFormSet, TrabajoForm, opciones_maquina
from .permisos import (
    requiere_anular,
    requiere_cierre,
    requiere_notas,
    requiere_preparar,
    requiere_ver,
)

LIMITE_LISTADO = 200
# FoxPro tiene renglones de pedido que nunca se cerraron (entregas sin cargar):
# por defecto se ocultan los de más de un año, con opción de verlos todos.
DIAS_PEDIDOS_RECIENTES = 365

FILTROS_ESTADO = {
    "activos": "Activos",
    est.EN_COLA: "En cola",
    est.TRABAJO_EN_PROCESO: "En proceso",
    est.TERMINADO: "Terminados en planta",
    est.RETIRADO: "Retirados",
    "todos": "Todos",
}


def _usuario(request) -> str:
    return request.user.get_username()


def _fecha_param(request, nombre="fecha") -> date:
    try:
        return date.fromisoformat(request.GET.get(nombre, ""))
    except ValueError:
        return timezone.localdate()


def _volver_seguro(request, destino: str | None, por_defecto: str) -> str:
    if destino and url_has_allowed_host_and_scheme(
        destino, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return destino
    return por_defecto


# --- lista de pendientes -----------------------------------------------------
@requiere_ver
def pendientes(request):
    filtro = request.GET.get("estado", "activos")
    if filtro not in FILTROS_ESTADO:
        filtro = "activos"
    texto = request.GET.get("q", "").strip()

    trabajos = est.estado_trabajos()
    if filtro == "activos":
        trabajos = [t for t in trabajos if t.activo]
    elif filtro != "todos":
        trabajos = [t for t in trabajos if t.estado == filtro]
    if texto:
        trabajos = [t for t in trabajos if texto.lower() in _texto_busqueda(t)]

    contexto = {
        "trabajos": trabajos,
        "filtro": filtro,
        "filtros": FILTROS_ESTADO,
        "q": texto,
        "preguntas": notas_srv.preguntas_abiertas([t.trabajo_id for t in trabajos]),
    }
    if request.htmx:
        return render(request, "oficina/parciales/tabla_pendientes.html", contexto)
    return render(request, "oficina/pendientes.html", contexto)


def _texto_busqueda(t: est.EstadoTrabajo) -> str:
    r = t.revision
    partes = [r.plano, r.plano_descripcion, r.cliente_nombre, r.pedido_id, r.cotizacion_id]
    return " ".join(str(p) for p in partes if p).lower()


# --- orígenes (FoxPro) -------------------------------------------------------
def _listado_origen(
    request, *, modelo, campos_texto, campo_numero, tabla, titulo, campo_fecha=None
):
    texto = request.GET.get("q", "").strip()
    qs = modelo.objects.all()
    if texto:
        filtro = Q()
        for campo in campos_texto:
            filtro |= Q(**{f"{campo}__icontains": texto})
        if texto.isdigit():
            filtro |= Q(**{campo_numero: int(texto)})
        qs = qs.filter(filtro)
    # Con `campo_fecha`, por defecto solo los recientes (los sin fecha cuentan como viejos).
    todos = campo_fecha is None or request.GET.get("todos") == "1"
    ocultos = 0
    if not todos:
        desde = timezone.localdate() - timedelta(days=DIAS_PEDIDOS_RECIENTES)
        recientes = Q(**{f"{campo_fecha}__gte": desde})
        ocultos = qs.exclude(recientes).count()
        qs = qs.filter(recientes)
    filas = list(qs[:LIMITE_LISTADO])
    con_trabajo = est.refs_con_trabajo_activo()
    contexto = {
        "filas": filas,
        "q": texto,
        "filtra_antiguedad": campo_fecha is not None,
        "todos": todos,
        "ocultos": ocultos,
        "titulo": titulo,
        "con_trabajo": con_trabajo,
        "duplicados": (
            est.posibles_duplicados(filas, con_trabajo) if modelo is PedidoPendiente else {}
        ),
        "limite": LIMITE_LISTADO,
        "tabla": f"oficina/parciales/{tabla}",
    }
    if request.htmx:
        return render(request, contexto["tabla"], contexto)
    return render(request, "oficina/origen.html", contexto)


@requiere_ver
def pedidos(request):
    return _listado_origen(
        request,
        modelo=PedidoPendiente,
        campos_texto=["plano", "cliente", "orden_compra", "plano_descripcion"],
        campo_numero="pedido_id",
        tabla="tabla_pedidos.html",
        titulo="Pedidos con pendiente",
        campo_fecha="fecha_pedido",
    )


@requiere_ver
def cotizaciones(request):
    return _listado_origen(
        request,
        modelo=CotizacionSinPedido,
        campos_texto=["plano", "cliente", "plano_descripcion"],
        campo_numero="cotizacion_id",
        tabla="tabla_cotizaciones.html",
        titulo="Cotizaciones sin pedido",
    )


# --- clientes ------------------------------------------------------------------
def _abierto_por_cliente() -> dict:
    """{cliente_id: {"pedidos": n, "cotizaciones": n, "trabajos": n}} de lo abierto."""
    conteo: dict = {}

    def sumar(cliente_id, clave):
        if cliente_id is not None:
            fila = conteo.setdefault(cliente_id, {"pedidos": 0, "cotizaciones": 0, "trabajos": 0})
            fila[clave] += 1

    for cliente_id in PedidoPendiente.objects.values_list("cliente_id", flat=True):
        sumar(cliente_id, "pedidos")
    for cliente_id in CotizacionSinPedido.objects.values_list("cliente_id", flat=True):
        sumar(cliente_id, "cotizaciones")
    for t in est.estado_trabajos(solo_activos=True):
        sumar(t.revision.cliente_id, "trabajos")
    return conteo


@requiere_ver
def clientes(request):
    texto = request.GET.get("q", "").strip()
    todos = request.GET.get("todos") == "1"
    abierto = _abierto_por_cliente()
    qs = Cliente.objects.all()
    if texto:
        filtro = Q(razon_social__icontains=texto) | Q(cuit__icontains=texto)
        if texto.isdigit():
            filtro |= Q(cliente_id=int(texto))
        qs = qs.filter(filtro)
    elif not todos:
        # Por defecto, solo los clientes con algo abierto.
        qs = qs.filter(cliente_id__in=list(abierto))
    vacio = {"pedidos": 0, "cotizaciones": 0, "trabajos": 0}
    filas = [(c, abierto.get(c.cliente_id, vacio)) for c in qs[:LIMITE_LISTADO]]
    contexto = {"filas": filas, "q": texto, "todos": todos, "limite": LIMITE_LISTADO}
    if request.htmx:
        return render(request, "oficina/parciales/tabla_clientes.html", contexto)
    return render(request, "oficina/clientes.html", contexto)


@requiere_ver
def cliente_detalle(request, cliente_id):
    cliente = Cliente.objects.filter(cliente_id=cliente_id).first()
    if cliente is None:
        raise Http404("El cliente no existe.")
    trabajos = [
        t for t in est.estado_trabajos() if t.revision.cliente_id == cliente_id and t.activo
    ]
    pedidos = list(PedidoPendiente.objects.filter(cliente_id=cliente_id))
    con_trabajo = est.refs_con_trabajo_activo()
    return render(
        request,
        "oficina/cliente.html",
        {
            "cliente": cliente,
            "pedidos": pedidos,
            "cotizaciones": list(CotizacionSinPedido.objects.filter(cliente_id=cliente_id)),
            "trabajos": trabajos,
            "con_trabajo": con_trabajo,
            "duplicados": est.posibles_duplicados(pedidos, con_trabajo),
            "limite": LIMITE_LISTADO,
        },
    )


# --- preparar trabajo (alta y revisión) --------------------------------------
def _datos_desde_origen(origen: str, ref: str | None) -> tuple[DatosTrabajo, dict]:
    """Datos iniciales según el renglón de FoxPro (se vuelven a leer en cada POST)."""
    if origen == TrabajoRevision.Origen.PEDIDO:
        fila = PedidoPendiente.objects.filter(pk=ref).first()
        if fila is None:
            raise Http404("El renglón de pedido ya no está pendiente.")
        datos = DatosTrabajo(
            plano=fila.plano,
            origen=origen,
            origen_ref=fila.pk,
            pedido_id=fila.pedido_id,
            plano_descripcion=fila.plano_descripcion,
            cliente_id=fila.cliente_id,
            cliente_nombre=fila.cliente,
            cantidad=fila.cantidad_pendiente,
        )
        return datos, {"pedido": fila}
    if origen == TrabajoRevision.Origen.COTIZACION:
        fila = CotizacionSinPedido.objects.filter(pk=ref).first()
        if fila is None:
            raise Http404("La cotización ya no está disponible.")
        datos = DatosTrabajo(
            plano=fila.plano,
            origen=origen,
            origen_ref=fila.pk,
            cotizacion_id=fila.cotizacion_id,
            plano_descripcion=fila.plano_descripcion,
            cliente_id=fila.cliente_id,
            cliente_nombre=fila.cliente,
            cantidad=fila.cantidad,
        )
        return datos, {"cotizacion": fila}
    if origen == TrabajoRevision.Origen.MANUAL:
        return DatosTrabajo(plano=""), {}
    raise Http404("Origen desconocido.")


def _datos_desde_revision(r: TrabajoRevision) -> DatosTrabajo:
    return DatosTrabajo(
        plano=r.plano,
        origen=r.origen,
        origen_ref=r.origen_ref,
        pedido_id=r.pedido_id,
        cotizacion_id=r.cotizacion_id,
        plano_descripcion=r.plano_descripcion,
        cliente_id=r.cliente_id,
        cliente_nombre=r.cliente_nombre,
        cantidad=r.cantidad,
        urgencia=r.urgencia,
        fecha_entrega_estimada=r.fecha_entrega_estimada,
        observaciones=r.observaciones,
    )


CAMPOS_FORM = [
    "plano",
    "plano_descripcion",
    "pedido_id",
    "cliente_nombre",
    "cantidad",
    "urgencia",
    "fecha_entrega_estimada",
    "observaciones",
]


def _inicial_operaciones(operaciones: list[DatosOperacion]) -> list[dict]:
    return [
        {
            "maquina_id": op.maquina_id,
            "descripcion": op.descripcion,
            "observaciones": op.observaciones,
            "operacion_id": op.operacion_id,
        }
        for op in operaciones
    ]


def _formularios(request, datos: DatosTrabajo, operaciones: list[DatosOperacion]):
    """Formulario del trabajo + formset de operaciones (con "Agregar operación")."""
    ids_maquina = [op.maquina_id for op in operaciones]
    inicial = {c: getattr(datos, c) for c in CAMPOS_FORM}
    if request.method != "POST":
        form = TrabajoForm(initial=inicial)
        formset = OperacionFormSet(
            initial=_inicial_operaciones(operaciones),
            prefix="ops",
            form_kwargs={"opciones": opciones_maquina(ids_maquina)},
        )
    else:
        post = request.POST.copy()
        if post.get("accion") == "agregar":
            post["ops-TOTAL_FORMS"] = str(int(post.get("ops-TOTAL_FORMS", 0)) + 1)
        ids_maquina += [
            int(v) for k, v in post.items() if k.endswith("-maquina_id") and v.isdigit()
        ]
        form = TrabajoForm(post, initial=inicial)
        formset = OperacionFormSet(
            post, prefix="ops", form_kwargs={"opciones": opciones_maquina(ids_maquina)}
        )
    # El número de pedido de un renglón de FoxPro no se edita: sale del origen.
    if datos.origen == TrabajoRevision.Origen.PEDIDO:
        form.fields["pedido_id"].disabled = True
        form.fields["pedido_id"].help_text = ""
    return form, formset


def _tiene_contenido(form) -> bool:
    d = form.cleaned_data
    return any(d.get(c) for c in ("maquina_id", "descripcion", "observaciones", "operacion_id"))


def _operaciones_validas(formset) -> list[DatosOperacion]:
    return [
        DatosOperacion(
            maquina_id=f.cleaned_data.get("maquina_id"),
            descripcion=f.cleaned_data.get("descripcion"),
            observaciones=f.cleaned_data.get("observaciones"),
            operacion_id=f.cleaned_data.get("operacion_id"),
        )
        for f in formset.forms
        if f.cleaned_data and not f.cleaned_data.get("DELETE") and _tiene_contenido(f)
    ]


def _aplicar_form(datos: DatosTrabajo, form) -> DatosTrabajo:
    for campo in CAMPOS_FORM:
        setattr(datos, campo, form.cleaned_data.get(campo))
    return datos


def _guardar_si_corresponde(request, form, formset, guardar):
    """Valida y llama a `guardar`. Devuelve la revisión grabada o None."""
    if request.method != "POST" or request.POST.get("accion") != "guardar":
        return None
    if not (form.is_valid() and formset.is_valid()):
        return None
    try:
        return guardar(_operaciones_validas(formset))
    except ReglaDeNegocioError as error:
        form.add_error(None, str(error))
        return None


def _render_preparar(request, contexto):
    if request.htmx and request.POST.get("accion") == "agregar":
        return render(request, "oficina/parciales/form_trabajo.html", contexto)
    return render(request, "oficina/preparar.html", contexto)


@requiere_preparar
def trabajo_nuevo(request):
    origen = request.GET.get("origen", TrabajoRevision.Origen.MANUAL)
    datos, extra = _datos_desde_origen(origen, request.GET.get("ref"))

    if datos.origen_ref and (existente := trabajo_activo_para(datos.origen_ref)):
        messages.info(request, "Ese renglón ya está en la lista de pendientes.")
        return redirect("oficina:trabajo", trabajo_id=existente.trabajo_id)

    if "pedido" in extra:
        parecido = est.posibles_duplicados([extra["pedido"]], set()).get(datos.origen_ref)
        if parecido is not None and parecido.revision.pedido_id == datos.pedido_id:
            # Ya se vinculó a mano: el trabajo (p. ej., de la cotización) tiene este pedido.
            messages.info(request, "Ese pedido ya está cargado en un trabajo de pendientes.")
            return redirect("oficina:trabajo", trabajo_id=parecido.trabajo_id)
        if parecido is not None:
            extra["posible_duplicado"] = parecido

    sugerida = ruta_sugerida(datos.plano) if datos.plano else []
    form, formset = _formularios(request, datos, sugerida or [DatosOperacion()])

    revision = _guardar_si_corresponde(
        request,
        form,
        formset,
        lambda ops: crear_trabajo(_aplicar_form(datos, form), ops, _usuario(request)),
    )
    if revision:
        messages.success(request, f"Trabajo {revision.plano} agregado a pendientes.")
        return redirect("oficina:trabajo", trabajo_id=revision.trabajo_id)

    return _render_preparar(
        request,
        {
            "form": form,
            "formset": formset,
            "datos": datos,
            "titulo": "Preparar trabajo",
            "accion_url": f"{reverse('oficina:trabajo_nuevo')}?{request.GET.urlencode()}",
            "ruta_sugerida": bool(sugerida),
            **extra,
        },
    )


def _estado_o_404(trabajo_id) -> est.EstadoTrabajo:
    estado = est.estado_trabajo(trabajo_id)
    if estado is None:
        raise Http404("El trabajo no existe.")
    return estado


@requiere_ver
def trabajo_detalle(request, trabajo_id):
    estado = _estado_o_404(trabajo_id)
    eventos = list(
        Evento.objects.filter(trabajo_id=trabajo_id)
        .select_related("operario", "anula_evento")
        .order_by("-ocurrido_en", "-registrado_en")
    )
    return render(
        request,
        "oficina/trabajo.html",
        {
            "t": estado,
            "revisiones": TrabajoRevision.objects.filter(trabajo_id=trabajo_id).order_by(
                "-revision"
            ),
            "eventos": eventos,
            "anulados": {e.anula_evento_id for e in eventos if e.anula_evento_id},
            "operaciones": {o.operacion.operacion_id: o for o in estado.operaciones},
            "hilos": notas_srv.hilos_de_trabajo(trabajo_id),
            "tipos_nota": [(t, Nota.Tipo(t).label) for t in notas_srv.TIPOS_INICIALES],
        },
    )


@requiere_notas
@require_POST
def nota_nueva(request, trabajo_id):
    """Observación, sugerencia, pregunta o respuesta escrita desde oficina."""
    _estado_o_404(trabajo_id)
    responde_a = request.POST.get("responde_a") or None
    try:
        notas_srv.crear_nota(
            trabajo_id=trabajo_id,
            tipo=Nota.Tipo.RESPUESTA if responde_a else request.POST.get("tipo", ""),
            texto=request.POST.get("texto", ""),
            operacion_id=request.POST.get("operacion_id") or None,
            responde_a_id=responde_a,
            autor=request.user.get_full_name() or request.user.get_username(),
            usuario_id=request.user.pk,
        )
    except ReglaDeNegocioError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Nota agregada.")
    return redirect(reverse("oficina:trabajo", args=[trabajo_id]) + "#notas")


@requiere_preparar
def trabajo_revisar(request, trabajo_id):
    estado = _estado_o_404(trabajo_id)
    actual = estado.revision
    if actual.tipo == TrabajoRevision.Tipo.RETIRO:
        messages.error(request, "El trabajo está retirado: no se puede revisar.")
        return redirect("oficina:trabajo", trabajo_id=trabajo_id)

    datos = _datos_desde_revision(actual)
    ops = [
        DatosOperacion(
            o.operacion.maquina_id,
            o.operacion.descripcion,
            o.operacion.observaciones,
            o.operacion.operacion_id,
        )
        for o in estado.operaciones
    ]
    form, formset = _formularios(request, datos, ops)

    def guardar(operaciones):
        try:
            base = int(request.POST.get("revision_base", actual.revision))
        except ValueError:
            base = actual.revision
        return revisar_trabajo(
            trabajo_id,
            _aplicar_form(datos, form),
            operaciones,
            _usuario(request),
            revision_base=base,
        )

    revision = _guardar_si_corresponde(request, form, formset, guardar)
    if revision:
        messages.success(request, f"Revisión {revision.revision} guardada.")
        return redirect("oficina:trabajo", trabajo_id=trabajo_id)

    return _render_preparar(
        request,
        {
            "form": form,
            "formset": formset,
            "datos": datos,
            "titulo": f"Revisar trabajo {actual.plano}",
            "accion_url": reverse("oficina:trabajo_revisar", args=[trabajo_id]),
            "revision_base": actual.revision,
            "t": estado,
            "con_registros": {
                str(o.operacion.operacion_id) for o in estado.operaciones if o.ultimo_evento
            },
        },
    )


@requiere_preparar
@require_POST
def trabajo_retirar(request, trabajo_id):
    form = MotivoForm(request.POST)
    motivo = form.cleaned_data.get("motivo") if form.is_valid() else None
    try:
        retirar_trabajo(trabajo_id, _usuario(request), motivo)
    except ReglaDeNegocioError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Trabajo retirado de la lista de pendientes.")
    return redirect("oficina:trabajo", trabajo_id=trabajo_id)


# --- registros del día y anulaciones -----------------------------------------
@requiere_ver
def registros(request):
    fecha = _fecha_param(request)
    eventos = list(eventos_del_dia(fecha))
    revisiones = {r.trabajo_id: r for r in est.ultimas_revisiones({e.trabajo_id for e in eventos})}
    return render(
        request,
        "oficina/registros.html",
        {
            "fecha": fecha,
            "eventos": eventos,
            "resumen": resumen_dia(fecha),
            "revisiones": revisiones,
        },
    )


@requiere_anular
@require_POST
def evento_anular(request, evento_id):
    form = MotivoForm(request.POST)
    motivo = form.cleaned_data.get("motivo") if form.is_valid() else None
    try:
        anular_evento(evento_id, _usuario(request), motivo)
    except ReglaDeNegocioError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Registro anulado.")
    return redirect(
        _volver_seguro(request, request.POST.get("volver"), reverse("oficina:registros"))
    )


# --- cierre del día (supervisor) ---------------------------------------------
@requiere_cierre
def cierre(request):
    if request.method == "POST":
        try:
            fecha = date.fromisoformat(request.POST.get("fecha", ""))
        except ValueError:
            messages.error(request, "Fecha inválida.")
            return redirect("oficina:cierre")
        observaciones = request.POST.get("observaciones")
        try:
            if request.POST.get("accion") == "reabrir":
                reabrir_dia(fecha, _usuario(request), observaciones)
                messages.success(request, f"Día {fecha:%d/%m/%Y} reabierto.")
            else:
                cerrar_dia(fecha, _usuario(request), observaciones)
                messages.success(request, f"Día {fecha:%d/%m/%Y} cerrado.")
        except ReglaDeNegocioError as error:
            messages.error(request, str(error))
        return redirect(f"{reverse('oficina:cierre')}?fecha={fecha.isoformat()}")

    fecha = _fecha_param(request)
    return render(
        request,
        "oficina/cierre.html",
        {"fecha": fecha, "resumen": resumen_dia(fecha), "hoy": timezone.localdate()},
    )


# --- probar como operario (solo superusuario) ------------------------------------
solo_superusuario = user_passes_test(lambda u: u.is_active and u.is_superuser)


@require_POST
@solo_superusuario
def prueba_entrar(request):
    """Crea (si hace falta) el usuario «operario» y abre el kiosco en modo prueba."""
    prueba.usuario_prueba(crear=True)
    request.session[prueba.SESION_PRUEBA] = True
    # Al entrar se trae la lista al día (y al usuario «operario», si es nuevo).
    return redirect(reverse("kiosco:inicio") + "?actualizar=1")


@require_POST
@solo_superusuario
def prueba_salir(request):
    request.session.pop(prueba.SESION_PRUEBA, None)
    messages.info(request, "Saliste del modo prueba del kiosco.")
    return redirect("oficina:pendientes")


@require_POST
@solo_superusuario
def prueba_deshacer(request):
    """Anula todos los registros vigentes del operario de prueba."""
    operario_id = prueba.operario_prueba_id()
    anulados = 0
    cerrados = 0
    if operario_id is not None:
        ya_anulados = Evento.objects.exclude(anula_evento=None).values("anula_evento_id")
        vigentes = (
            Evento.objects.filter(operario_id=operario_id)
            .exclude(tipo=Evento.Tipo.ANULACION)
            .exclude(evento_id__in=ya_anulados)
            .order_by("-ocurrido_en")
        )
        for evento in vigentes:
            try:
                anular_evento(evento.evento_id, request.user.get_username(), "Limpieza de pruebas")
            except ReglaDeNegocioError:
                cerrados += 1
            else:
                anulados += 1
    if anulados:
        texto = "Se anuló 1 registro" if anulados == 1 else f"Se anularon {anulados} registros"
        messages.success(request, f"{texto} de prueba.")
    else:
        messages.info(request, "No había registros de prueba para anular.")
    if cerrados:
        messages.warning(
            request,
            f"{cerrados} registros de prueba son de días cerrados: reabrí el día para anularlos.",
        )
    volver = request.POST.get("volver", "")
    if not url_has_allowed_host_and_scheme(volver, allowed_hosts={request.get_host()}):
        volver = reverse("oficina:pendientes")
    return redirect(volver)
