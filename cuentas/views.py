"""Ingreso por nombre: si el usuario tiene contraseña, recién ahí se pide.

Los usuarios sin contraseña (operarios) no entran por acá: registran desde el
kiosco de planta, que no se publica en internet (ver ADR 0007).
"""

from django.conf import settings
from django.contrib.auth import authenticate, login
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters

from . import intentos
from .nombres import buscar_usuario

PLANTILLA = "cuentas/ingreso.html"


def _destino(request) -> str:
    siguiente = request.POST.get("next") or request.GET.get("next") or ""
    if url_has_allowed_host_and_scheme(
        siguiente, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return siguiente
    return settings.LOGIN_REDIRECT_URL


@sensitive_post_parameters("contrasena")
@csrf_protect
@never_cache
def ingresar(request):
    contexto = {"next": request.POST.get("next") or request.GET.get("next", "")}
    if request.method != "POST":
        return render(request, PLANTILLA, contexto)

    nombre = request.POST.get("nombre", "").strip()
    contexto["nombre"] = nombre
    if intentos.bloqueado(request, nombre):
        contexto["error"] = "Demasiados intentos. Probá de nuevo en unos minutos."
        return render(request, PLANTILLA, contexto, status=429)

    usuario = buscar_usuario(nombre)
    if usuario is None:
        intentos.registrar_fallo(request, nombre)
        contexto["error"] = "No encontramos ese nombre."
        return render(request, PLANTILLA, contexto, status=401)
    if not usuario.has_usable_password():
        contexto["error"] = (
            "Tu usuario no tiene contraseña: los avances se registran desde el kiosco de planta."
        )
        return render(request, PLANTILLA, contexto, status=403)

    contexto["pedir_contrasena"] = True
    contexto["nombre"] = usuario.username
    if "contrasena" not in request.POST:
        return render(request, PLANTILLA, contexto)

    autenticado = authenticate(
        request, username=usuario.username, password=request.POST.get("contrasena", "")
    )
    if autenticado is None:
        intentos.registrar_fallo(request, nombre)
        contexto["error"] = "Contraseña incorrecta."
        return render(request, PLANTILLA, contexto, status=401)
    intentos.olvidar(request, nombre)
    login(request, autenticado)
    return redirect(_destino(request))
