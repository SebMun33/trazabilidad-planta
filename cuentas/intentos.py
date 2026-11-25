"""Límite de intentos de ingreso, guardado en la base.

Se guarda en la base (no en la caché en memoria) para que el límite sea el
mismo en todos los procesos de Gunicorn y sobreviva a los reinicios.

Dos límites en una ventana de 15 minutos:

- **Por origen** (IP + nombre): 5 fallos. Quien se equivoca se bloquea a sí
  mismo, no a la persona dueña del nombre.
- **Por nombre** (todas las IP juntas): 30 fallos. Frena a quien prueba
  contraseñas cambiando de IP. Es lo único que un tercero podría usar para
  bloquear a otro, y le exige 30 intentos.

Detrás del proxy de Render, `REMOTE_ADDR` es el proxy (igual para todos): con
`IP_DESDE_X_FORWARDED_FOR` se toma la IP del cliente del encabezado
`X-Forwarded-For`. Ese valor se puede falsificar, pero falsificarlo solo
esquiva el límite por origen; el límite por nombre sigue valiendo.
"""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .models import IntentoIngreso
from .nombres import normalizar

VENTANA = timedelta(minutes=15)
MAX_POR_ORIGEN = 5
MAX_POR_NOMBRE = 30


def ip_cliente(request) -> str:
    if settings.IP_DESDE_X_FORWARDED_FOR:
        reenviada = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if reenviada:
            return reenviada.split(",")[0].strip()[:45]
    return request.META.get("REMOTE_ADDR", "")[:45]


def _recientes(nombre: str):
    return IntentoIngreso.objects.filter(
        nombre=normalizar(nombre), creado_en__gte=timezone.now() - VENTANA
    )


def bloqueado(request, nombre: str) -> bool:
    recientes = _recientes(nombre)
    if recientes.filter(ip=ip_cliente(request)).count() >= MAX_POR_ORIGEN:
        return True
    return recientes.count() >= MAX_POR_NOMBRE


def registrar_fallo(request, nombre: str) -> None:
    IntentoIngreso.objects.filter(creado_en__lt=timezone.now() - VENTANA).delete()
    IntentoIngreso.objects.create(nombre=normalizar(nombre)[:150], ip=ip_cliente(request))


def olvidar(request, nombre: str) -> None:
    """Ingreso correcto: se borran los fallos de ese origen."""
    IntentoIngreso.objects.filter(nombre=normalizar(nombre), ip=ip_cliente(request)).delete()
