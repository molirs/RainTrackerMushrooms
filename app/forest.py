"""Capa de tipos de bosque: servicios WMS oficiales que el mapa superpone a la lluvia.

El navegador pide las imágenes directamente a cada WMS. Aquí solo se comprueba qué servicio responde
(el del MITECO a veces cae entero) y se consulta qué bosque hay en un punto (GetFeatureInfo), porque
esa respuesta no siempre trae CORS y cada servidor la da en un formato distinto.
"""
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET

from app.collectors.base import PoliteSession

log = logging.getLogger(__name__)

# Por orden de preferencia: el primero disponible es el que se muestra por defecto
LAYERS = [
    {
        "id": "mfe", "label": "Mapa Forestal de España (MITECO)",
        "detail": "Especie dominante: hayedo, pinar, robledal, encinar, bosque mixto…",
        "url": "https://wms.mapama.gob.es/sig/Biodiversidad/MFE/wms.aspx", "version": "1.1.1",
        "layer": None,  # se lee del GetCapabilities
        "info_format": "text/xml",
        "attribution": '© <a href="https://www.miteco.gob.es/es/biodiversidad/temas/inventarios-nacionales/'
                       'mapa-forestal-espana.html">MITECO</a> – Mapa Forestal de España',
    },
    {
        "id": "ign", "label": "Ocupación del suelo (IGN)",
        "detail": "Solo frondosas, coníferas o bosque mixto (SIOSE / CORINE Land Cover).",
        "url": "https://servicios.idee.es/wms-inspire/ocupacion-suelo", "version": "1.3.0",
        "layer": "LC.LandCoverSurfaces",
        "info_format": "application/json",
        "legend": "https://servicios.idee.es/wms-inspire/ocupacion-suelo/leyendas/cubierta-terrestre.png",
        "attribution": '© <a href="https://www.ign.es">IGN</a> – SIOSE, CORINE Land Cover',
        # Solo bosques: el navegador deja visibles estos colores del WMS (CORINE hasta zoom 13, SIOSE desde
        # el 14), los repinta con "color" y vuelve transparente todo lo demás (cultivos, urbano, matorral…).
        "classes": [
            {"label": "Frondosas", "hint": "hayedos, robledales, encinares, quejigares…", "color": "#9ccc3d",
             "codes": [311], "match": ["#80ff00", "#50b051"]},
            {"label": "Coníferas", "hint": "pinares, abetales", "color": "#1b5e20",
             "codes": [312], "match": ["#00a600", "#109c69"]},
            {"label": "Bosque mixto", "hint": "frondosas y coníferas mezcladas", "color": "#4e9a52",
             "codes": [313], "match": ["#4dff00", "#38a65d"]},
        ],
    },
]
OK_TTL, FAIL_TTL = 6 * 3600, 15 * 60

_session = PoliteSession(min_interval=0.2, retries=0)
_status: dict[str, tuple[float, str | None]] = {}  # id -> (comprobado en, capa WMS o None si no responde)
_lock = threading.Lock()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _first_layer(xml: bytes) -> str | None:
    """Primera capa con nombre de un GetCapabilities, o None si el servidor devuelve una excepción."""
    root = ET.fromstring(xml)
    if "Exception" in _local(root.tag):
        return None
    names = []
    for layer in root.iter():
        if _local(layer.tag) == "Layer":
            names += [n.text.strip() for n in layer if _local(n.tag) == "Name" and n.text]
    # La capa raíz suele agrupar a las demás: se prefiere la primera hoja con nombre
    return names[1] if len(names) > 1 else (names[0] if names else None)


def _check(cfg: dict) -> str | None:
    now = time.time()
    with _lock:
        cached = _status.get(cfg["id"])
        if cached and now - cached[0] < (OK_TTL if cached[1] else FAIL_TTL):
            return cached[1]
    layer = None
    try:
        r = _session.get(cfg["url"], params={"SERVICE": "WMS", "REQUEST": "GetCapabilities",
                                             "VERSION": cfg["version"]}, timeout=12)
        r.raise_for_status()
        found = _first_layer(r.content)
        layer = (cfg["layer"] or found) if found else None
        if not layer:
            log.warning("Capa forestal %s: el WMS no ofrece capas (%s)", cfg["id"], r.text[:120])
    except Exception as e:  # noqa: BLE001 - una capa caída no debe romper el resto
        log.warning("Capa forestal %s no disponible: %s", cfg["id"], e)
    with _lock:
        _status[cfg["id"]] = (now, layer)
    return layer


def layers() -> list[dict]:
    out = []
    for cfg in LAYERS:
        layer = _check(cfg)
        out.append({k: cfg.get(k) for k in ("id", "label", "detail", "url", "version", "attribution", "legend",
                                            "classes")}
                   | {"layer": layer, "available": layer is not None})
    return out


# ---- Qué bosque hay en un punto ------------------------------------------------------------------
PREFERRED = re.compile(r"forarb|formaci|especie|^sp1|nom_?sp|codiige_valor|^valor$|definici|tipo", re.I)
SKIP = re.compile(r"^(id|objectid|fid|shape|geom|the_geom|superf|area|perim|fecha|hilucs|iberpix|codi|cod_)", re.I)


def _fields_from_xml(xml: bytes) -> dict[str, str]:
    """Atributos del primer objeto de una respuesta XML/GML (ESRI los pone como atributos de <FIELDS>)."""
    root = ET.fromstring(xml)
    if "Exception" in _local(root.tag):
        return {}
    for el in root.iter():
        if el.attrib and _local(el.tag).upper() == "FIELDS":
            return {_local(k): v for k, v in el.attrib.items()}
    out = {}
    for el in root.iter():
        if len(el) == 0 and el.text and el.text.strip() and "}" not in (el.text or ""):
            out.setdefault(_local(el.tag), el.text.strip())
    return out


def _clean(fields: dict) -> dict[str, str]:
    out = {}
    for k, v in fields.items():
        v = str(v).strip() if v is not None else ""
        if v and v.lower() not in ("null", "none") and (PREFERRED.search(k) or not SKIP.search(k)):
            out[k] = v
    return out


def info(lat: float, lon: float, layer_id: str | None = None) -> dict:
    from app.api import ApiError
    cfg = next((c for c in LAYERS if c["id"] == layer_id), None) if layer_id else None
    if layer_id and not cfg:
        raise ApiError(404, "Capa forestal desconocida")
    candidates = [cfg] if cfg else LAYERS
    for c in candidates:
        layer = _check(c)
        if not layer:
            continue
        d = 0.0005  # ~50 m: a esta escala el IGN responde con SIOSE de alta resolución
        params = {"SERVICE": "WMS", "VERSION": c["version"], "REQUEST": "GetFeatureInfo", "LAYERS": layer,
                  "QUERY_LAYERS": layer, "STYLES": "", "WIDTH": 101, "HEIGHT": 101,
                  "INFO_FORMAT": c["info_format"], "FEATURE_COUNT": 1}
        if c["version"] == "1.3.0":  # EPSG:4326 en 1.3.0 va en orden lat,lon
            params |= {"CRS": "EPSG:4326", "BBOX": f"{lat - d},{lon - d},{lat + d},{lon + d}", "I": 50, "J": 50}
        else:
            params |= {"SRS": "EPSG:4326", "BBOX": f"{lon - d},{lat - d},{lon + d},{lat + d}", "X": 50, "Y": 50}
        try:
            r = _session.get(c["url"], params=params, timeout=15)
            r.raise_for_status()
            if "json" in c["info_format"]:
                feats = r.json().get("features") or []
                fields = feats[0].get("properties", {}) if feats else {}
            else:
                fields = _fields_from_xml(r.content)
        except Exception as e:  # noqa: BLE001
            log.warning("GetFeatureInfo %s: %s", c["id"], e)
            continue
        if c.get("classes"):  # capa filtrada: lo que no es bosque no se nombra (no se ve en el mapa)
            code = fields.get("codiige") or fields.get("codigo_n3")
            cls = next((k for k in c["classes"] if str(code) in map(str, k["codes"])), None)
            return {"layer": c["id"], "source": c["label"], "label": cls["label"] if cls else None,
                    "hint": cls["hint"] if cls else None, "color": cls["color"] if cls else None, "fields": {}}
        fields = _clean(fields)
        label = next((v for k, v in fields.items() if PREFERRED.search(k)), None)
        return {"layer": c["id"], "source": c["label"], "label": label, "fields": dict(list(fields.items())[:8])}
    return {"layer": None, "source": None, "label": None, "fields": {}}
