#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
DYNATSIMO — Module de synchronisation et publication des rasters et de la base
de données PostgreSQL (précipitations & relation NDVI-CHIRPS) dans GeoServer.

Workspace : dynatsimo
Namespace URI : http://madatlas.mg/dynatsimo
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Force UTF-8 on Windows
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

import requests
from requests.adapters import HTTPAdapter
from requests.auth import HTTPBasicAuth

ROOT_DIR = Path(__file__).resolve().parents[1]
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT_DIR / ".env")
except ImportError:
    pass

CHIRPS_DIR = ROOT_DIR / "CHIRPS_data"
ISOHYETES_DIR = CHIRPS_DIR / "isohyetes"
MODIS_DIR = ROOT_DIR / "NDVI_MODIS"
NDVI_CHIRPS_DIR = ROOT_DIR / "NDVI_CHIRPS"
GPKG_EXPORT_PATH = ROOT_DIR / "public" / "data" / "dynatsimo_precipitation.gpkg"

# --- Paramètres GeoServer (configurables via variables d'environnement) ---
GEOSERVER_URL = os.getenv("GEOSERVER_URL", "https://data.madatlas.mg/geoserver").rstrip("/")
GS_USER = os.getenv("GEOSERVER_USER", "frabearimalala")
GS_PASSWORD = os.getenv("GEOSERVER_PASSWORD", "geoserver")
WORKSPACE = os.getenv("GEOSERVER_WORKSPACE", "dynatsimo")
NAMESPACE_URI = os.getenv("GEOSERVER_NAMESPACE", "http://madatlas.mg/dynatsimo")

AUTH = HTTPBasicAuth(GS_USER, GS_PASSWORD)
HEADERS_XML = {"Content-Type": "application/xml"}
HEADERS_JSON = {"Content-Type": "application/json", "Accept": "application/json"}
HEADERS_SLD = {"Content-Type": "application/vnd.ogc.sld+xml"}

_THREAD_LOCAL = threading.local()


def _get_session() -> requests.Session:
    """Retourne une session HTTP persistante par thread (keep-alive + pool)."""
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.auth = AUTH
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        _THREAD_LOCAL.session = sess
    return sess


# --- Styles SLD Rasters ---
SLD_CHIRPS = """<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld">
  <NamedLayer>
    <Name>chirps_style</Name>
    <UserStyle>
      <Title>Style CHIRPS Précipitations (mm)</Title>
      <FeatureTypeStyle>
        <Rule>
          <RasterSymbolizer>
            <ColorMap type="intervals">
              <ColorMapEntry color="#ffffff" quantity="0" opacity="0.0" label="0 mm"/>
              <ColorMapEntry color="#dbeafe" quantity="50" opacity="0.8" label="&lt; 50 mm"/>
              <ColorMapEntry color="#93c5fd" quantity="100" opacity="0.8" label="50 - 100 mm"/>
              <ColorMapEntry color="#3b82f6" quantity="200" opacity="0.85" label="100 - 200 mm"/>
              <ColorMapEntry color="#1d4ed8" quantity="350" opacity="0.85" label="200 - 350 mm"/>
              <ColorMapEntry color="#1e40af" quantity="500" opacity="0.9" label="350 - 500 mm"/>
              <ColorMapEntry color="#172554" quantity="2000" opacity="0.95" label="&gt; 500 mm"/>
            </ColorMap>
          </RasterSymbolizer>
        </Rule>
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
"""

SLD_NDVI_6CLASSES = """<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld">
  <NamedLayer>
    <Name>ndvi_6classes_style</Name>
    <UserStyle>
      <Title>Style NDVI MODIS 6 Classes DYNATSIMO</Title>
      <FeatureTypeStyle>
        <Rule>
          <RasterSymbolizer>
            <ColorMap type="values">
              <ColorMapEntry color="#000000" quantity="0" opacity="0.0" label="NoData"/>
              <ColorMapEntry color="#0c19ff" quantity="1" opacity="0.85" label="Eau"/>
              <ColorMapEntry color="#87360c" quantity="2" opacity="0.85" label="NDVI très faible"/>
              <ColorMapEntry color="#c46e2d" quantity="3" opacity="0.85" label="NDVI faible"/>
              <ColorMapEntry color="#96aa50" quantity="4" opacity="0.85" label="NDVI moyen"/>
              <ColorMapEntry color="#468237" quantity="5" opacity="0.85" label="NDVI élevé"/>
              <ColorMapEntry color="#194d1b" quantity="6" opacity="0.85" label="NDVI très élevé"/>
            </ColorMap>
          </RasterSymbolizer>
        </Rule>
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
"""

SLD_RELATION_5CLASSES = """<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld">
  <NamedLayer>
    <Name>style_relation_ndvi_chirps_5classes</Name>
    <UserStyle>
      <Title>Relation Mensuelle NDVI - CHIRPS (5 Classes)</Title>
      <FeatureTypeStyle>
        <Rule>
          <RasterSymbolizer>
            <ColorMap type="values">
              <ColorMapEntry color="#000000" quantity="0" opacity="0.0" label="NoData"/>
              <ColorMapEntry color="#dc2626" quantity="1" opacity="0.9" label="Grande sécheresse"/>
              <ColorMapEntry color="#ea580c" quantity="2" opacity="0.9" label="Manque d'eau"/>
              <ColorMapEntry color="#eab308" quantity="3" opacity="0.85" label="Situation normale"/>
              <ColorMapEntry color="#16a34a" quantity="4" opacity="0.9" label="Bonne pousse"/>
              <ColorMapEntry color="#15803d" quantity="5" opacity="0.95" label="Très verdoyant"/>
            </ColorMap>
          </RasterSymbolizer>
        </Rule>
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
"""

SLD_CORRELATION = """<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld">
  <NamedLayer>
    <Name>style_correlation_ndvi_chirps</Name>
    <UserStyle>
      <Title>Corrélation NDVI vs CHIRPS (-1 à +1)</Title>
      <FeatureTypeStyle>
        <Rule>
          <RasterSymbolizer>
            <ColorMap type="ramp">
              <ColorMapEntry color="#d73027" quantity="-1.0" opacity="0.9" label="-1.0 (Forte négative)"/>
              <ColorMapEntry color="#f46d43" quantity="-0.5" opacity="0.9" label="-0.5"/>
              <ColorMapEntry color="#fee08b" quantity="-0.1" opacity="0.8" label="-0.1"/>
              <ColorMapEntry color="#ffffbf" quantity="0.0" opacity="0.5" label="0.0 (Nulle)"/>
              <ColorMapEntry color="#d9ef8b" quantity="0.2" opacity="0.8" label="0.2 (Faible)"/>
              <ColorMapEntry color="#91cf60" quantity="0.5" opacity="0.9" label="0.5 (Modérée)"/>
              <ColorMapEntry color="#1a9850" quantity="0.8" opacity="0.95" label="0.8 (Forte)"/>
              <ColorMapEntry color="#006837" quantity="1.0" opacity="1.0" label="1.0 (Très forte)"/>
            </ColorMap>
          </RasterSymbolizer>
        </Rule>
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
"""

SLD_PVALUE = """<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld">
  <NamedLayer>
    <Name>style_pvalue_significativite</Name>
    <UserStyle>
      <Title>Significativité p-value</Title>
      <FeatureTypeStyle>
        <Rule>
          <RasterSymbolizer>
            <ColorMap type="intervals">
              <ColorMapEntry color="#006d2c" quantity="0.01" opacity="0.9" label="Très significatif (p &lt; 0.01)"/>
              <ColorMapEntry color="#74c476" quantity="0.05" opacity="0.8" label="Significatif (p &lt; 0.05)"/>
              <ColorMapEntry color="#cccccc" quantity="1.00" opacity="0.3" label="Non significatif (p &gt;= 0.05)"/>
            </ColorMap>
          </RasterSymbolizer>
        </Rule>
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
"""

SLD_LAG = """<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld">
  <NamedLayer>
    <Name>style_lag_optimal</Name>
    <UserStyle>
      <Title>Décalage Optimal NDVI-CHIRPS (Mois)</Title>
      <FeatureTypeStyle>
        <Rule>
          <RasterSymbolizer>
            <ColorMap type="values">
              <ColorMapEntry color="#ffff33" quantity="0" opacity="0.85" label="Lag 0 (Même mois)"/>
              <ColorMapEntry color="#4daf4a" quantity="1" opacity="0.85" label="Lag 1 (1 mois de retard)"/>
              <ColorMapEntry color="#377eb8" quantity="2" opacity="0.85" label="Lag 2 (2 mois de retard)"/>
            </ColorMap>
          </RasterSymbolizer>
        </Rule>
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
"""

SLD_SLOPE = """<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld">
  <NamedLayer>
    <Name>style_regression_slope</Name>
    <UserStyle>
      <Title>Sensibilité NDVI / Pluie (Pente x 100mm)</Title>
      <FeatureTypeStyle>
        <Rule>
          <RasterSymbolizer>
            <ColorMap type="ramp">
              <ColorMapEntry color="#b2182b" quantity="-0.001" opacity="0.8" label="Négatif"/>
              <ColorMapEntry color="#ffffff" quantity="0.0" opacity="0.4" label="0.0"/>
              <ColorMapEntry color="#c7eae5" quantity="0.0005" opacity="0.8" label="Faible sensibilité"/>
              <ColorMapEntry color="#35978f" quantity="0.0015" opacity="0.9" label="Sensibilité moyenne"/>
              <ColorMapEntry color="#003c30" quantity="0.0030" opacity="0.95" label="Forte sensibilité"/>
            </ColorMap>
          </RasterSymbolizer>
        </Rule>
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
"""

# --- Styles SLD Vecteurs (PostgreSQL / GeoPackage) ---
SLD_COMMUNES = """<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld" xmlns:ogc="http://www.opengis.net/ogc">
  <NamedLayer>
    <Name>style_communes_dynatsimo</Name>
    <UserStyle>
      <Title>Limites des Communes (Grand Sud)</Title>
      <FeatureTypeStyle>
        <Rule>
          <Name>Communes</Name>
          <PolygonSymbolizer>
            <Fill>
              <CssParameter name="fill">#f8fafc</CssParameter>
              <CssParameter name="fill-opacity">0.15</CssParameter>
            </Fill>
            <Stroke>
              <CssParameter name="stroke">#334155</CssParameter>
              <CssParameter name="stroke-width">0.8</CssParameter>
            </Stroke>
          </PolygonSymbolizer>
        </Rule>
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
"""


def _build_choropleth_sld(style_name: str, title: str, prop: str, bins: list[tuple[str, float | None, float | None, str]]) -> str:
    """Génère un SLD choroplèthe par classes pour une couche vectorielle."""
    rules_xml = []
    for label, min_v, max_v, color in bins:
        filters = []
        if min_v is not None:
            filters.append(f"<ogc:PropertyIsGreaterThanOrEqualTo><ogc:PropertyName>{prop}</ogc:PropertyName><ogc:Literal>{min_v}</ogc:Literal></ogc:PropertyIsGreaterThanOrEqualTo>")
        if max_v is not None:
            filters.append(f"<ogc:PropertyIsLessThan><ogc:PropertyName>{prop}</ogc:PropertyName><ogc:Literal>{max_v}</ogc:Literal></ogc:PropertyIsLessThan>")
        if len(filters) == 2:
            filter_block = f"<ogc:Filter><ogc:And>{filters[0]}{filters[1]}</ogc:And></ogc:Filter>"
        elif len(filters) == 1:
            filter_block = f"<ogc:Filter>{filters[0]}</ogc:Filter>"
        else:
            filter_block = ""
        rules_xml.append(
            f"""        <Rule>
          <Name>{label}</Name>
          <Title>{label}</Title>
          {filter_block}
          <PolygonSymbolizer>
            <Fill>
              <CssParameter name="fill">{color}</CssParameter>
              <CssParameter name="fill-opacity">0.82</CssParameter>
            </Fill>
            <Stroke>
              <CssParameter name="stroke">#1e293b</CssParameter>
              <CssParameter name="stroke-width">0.5</CssParameter>
            </Stroke>
          </PolygonSymbolizer>
        </Rule>"""
        )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld" xmlns:ogc="http://www.opengis.net/ogc">
  <NamedLayer>
    <Name>{style_name}</Name>
    <UserStyle>
      <Title>{title}</Title>
      <FeatureTypeStyle>
{chr(10).join(rules_xml)}
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
"""


SLD_PRECIP_MENSUELLE = _build_choropleth_sld(
    "style_precipitation_communes",
    "Précipitations Mensuelles par Commune (mm)",
    "precip",
    [
        ("&lt; 25 mm", None, 25, "#eff6ff"),
        ("25 - 50 mm", 25, 50, "#dbeafe"),
        ("50 - 100 mm", 50, 100, "#93c5fd"),
        ("100 - 200 mm", 100, 200, "#3b82f6"),
        ("200 - 350 mm", 200, 350, "#1d4ed8"),
        ("&gt;= 350 mm", 350, None, "#172554"),
    ],
)

SLD_PRECIP_ANNUELLE = _build_choropleth_sld(
    "style_precipitation_annuelle",
    "Précipitations Annuelles par Commune (mm)",
    "precip_annuelle",
    [
        ("&lt; 300 mm", None, 300, "#eff6ff"),
        ("300 - 500 mm", 300, 500, "#dbeafe"),
        ("500 - 750 mm", 500, 750, "#93c5fd"),
        ("750 - 1000 mm", 750, 1000, "#3b82f6"),
        ("1000 - 1300 mm", 1000, 1300, "#1d4ed8"),
        ("&gt;= 1300 mm", 1300, None, "#172554"),
    ],
)

SLD_CORR_COMMUNES = _build_choropleth_sld(
    "style_correlation_communes",
    "Corrélation Maximale NDVI-CHIRPS par Commune (r_max)",
    "r_max",
    [
        ("Faible (&lt; 0.3)", None, 0.3, "#fee08b"),
        ("Modérée (0.3 - 0.5)", 0.3, 0.5, "#d9ef8b"),
        ("Forte (0.5 - 0.7)", 0.5, 0.7, "#91cf60"),
        ("Très forte (&gt;= 0.7)", 0.7, None, "#1a9850"),
    ],
)


def test_connection() -> bool:
    """Vérifie la connexion et l'authentification avec GeoServer."""
    try:
        url = f"{GEOSERVER_URL}/rest/about/version.json"
        res = _get_session().get(url, headers=HEADERS_JSON, timeout=10)
        if res.status_code == 200:
            print(f"✓ Connecté avec succès à GeoServer ({GEOSERVER_URL}) en tant que '{GS_USER}'.")
            return True
        elif res.status_code == 401:
            print(f"❌ Erreur d'authentification GeoServer (401 Unauthorized) pour '{GS_USER}'.")
            return False
        else:
            print(f"⚠ Réponse inattendue de GeoServer : {res.status_code} - {res.text}")
            return False
    except requests.exceptions.RequestException as e:
        print(f"❌ Impossible de joindre GeoServer sur {GEOSERVER_URL} : {e}")
        return False


def ensure_workspace() -> bool:
    """Vérifie que le workspace existe, sinon le crée avec son Namespace URI."""
    sess = _get_session()
    url = f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}.json"
    res = sess.get(url, headers=HEADERS_JSON, timeout=15)
    if res.status_code == 404:
        print(f"→ Création de l'espace de travail '{WORKSPACE}'...")
        payload = f"<workspace><name>{WORKSPACE}</name></workspace>"
        create_res = sess.post(f"{GEOSERVER_URL}/rest/workspaces", data=payload, headers=HEADERS_XML, timeout=15)
        if create_res.status_code in (200, 201):
            ns_payload = f"<namespace><prefix>{WORKSPACE}</prefix><uri>{NAMESPACE_URI}</uri></namespace>"
            sess.put(f"{GEOSERVER_URL}/rest/namespaces/{WORKSPACE}", data=ns_payload, headers=HEADERS_XML, timeout=15)
            print(f"✓ Espace de travail '{WORKSPACE}' créé avec Namespace URI '{NAMESPACE_URI}'.")
            return True
        print(f"❌ Échec de création du workspace : {create_res.status_code} - {create_res.text}")
        return False
    elif res.status_code == 200:
        print(f"✓ Espace de travail '{WORKSPACE}' actif.")
        return True
    return False


def ensure_style(style_name: str, sld_body: str, update_existing: bool = False) -> bool:
    """Vérifie ou téléverse un style SLD dans le workspace."""
    sess = _get_session()
    url = f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/styles/{style_name}.json"
    res = sess.get(url, headers=HEADERS_JSON, timeout=15)
    if res.status_code == 404:
        print(f"→ Création du style SLD '{style_name}' dans '{WORKSPACE}'...")
        create_url = f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/styles?name={style_name}"
        res_post = sess.post(create_url, data=sld_body.encode("utf-8"), headers=HEADERS_SLD, timeout=15)
        if res_post.status_code in (200, 201):
            print(f"✓ Style '{style_name}' publié avec succès.")
            return True
        print(f"❌ Erreur lors de la création du style '{style_name}' : {res_post.status_code} - {res_post.text}")
        return False
    elif res.status_code == 200:
        if update_existing:
            put_url = f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/styles/{style_name}"
            sess.put(put_url, data=sld_body.encode("utf-8"), headers=HEADERS_SLD, timeout=15)
        print(f"✓ Style '{style_name}' déjà existant.")
        return True
    return False


def get_existing_coveragestores() -> set[str]:
    """Récupère l'ensemble des noms de CoverageStores déjà enregistrés dans le workspace."""
    url = f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/coveragestores.json"
    try:
        res = _get_session().get(url, headers=HEADERS_JSON, timeout=15)
        if res.status_code == 200:
            data = res.json()
            stores_node = data.get("coverageStores")
            if isinstance(stores_node, dict):
                stores = stores_node.get("coverageStore", [])
                if isinstance(stores, list):
                    return {s["name"] for s in stores if "name" in s}
                elif isinstance(stores, dict) and "name" in stores:
                    return {stores["name"]}
        return set()
    except Exception as e:
        print(f"⚠ Erreur lors de la lecture des coveragestores : {e}")
        return set()


def _configure_published_layer(
    sess: requests.Session,
    store_name: str,
    default_style: str | None,
    categorical: bool = False,
) -> None:
    """Applique le style SLD par défaut, la transparence et l'interpolation."""
    if default_style:
        layer_url = f"{GEOSERVER_URL}/rest/layers/{WORKSPACE}:{store_name}.xml"
        layer_payload = f"""<layer>
            <defaultStyle>
                <name>{WORKSPACE}:{default_style}</name>
                <workspace>{WORKSPACE}</workspace>
            </defaultStyle>
            <opaque>false</opaque>
        </layer>"""
        sess.put(layer_url, data=layer_payload, headers=HEADERS_XML, timeout=20)

    if categorical:
        cov_url = f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/coveragestores/{store_name}/coverages/{store_name}.xml"
        cov_payload = "<coverage><defaultInterpolationMethod>nearest neighbor</defaultInterpolationMethod></coverage>"
        sess.put(cov_url, data=cov_payload, headers=HEADERS_XML, timeout=20)


def publish_geotiff(
    file_path: Path,
    store_name: str,
    default_style: str | None = None,
    category: str = "rasters",
) -> bool:
    """
    Téléverse et publie un fichier GeoTIFF dans GeoServer via REST API.
    Utilise l'upload vers le répertoire de ressources (/rest/resource/data/{workspace}/...)
    suivi de la création du CoverageStore et de la Coverage (compatible geOrchestra/GeoServer 2.27+),
    avec repli sur /file.geotiff si nécessaire.
    """
    if not file_path.exists():
        print(f"❌ Fichier raster introuvable : {file_path}")
        return False

    sess = _get_session()
    categorical = (default_style or "") in (
        "ndvi_6classes_style",
        "style_relation_ndvi_chirps_5classes",
        "style_lag_optimal",
    )

    remote_rel_path = f"data/{WORKSPACE}/{category}/{store_name}.tif"
    resource_url = f"{GEOSERVER_URL}/rest/resource/{remote_rel_path}"

    try:
        # 1. Téléverser le GeoTIFF dans le répertoire de ressources du workspace
        with open(file_path, "rb") as f:
            res_put = sess.put(resource_url, data=f, headers={"Content-Type": "image/tiff"}, timeout=120)

        if res_put.status_code in (200, 201):
            # 2. Créer ou mettre à jour le CoverageStore pointant sur file:data/...
            cs_url = f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/coveragestores/{store_name}.json"
            cs_exists = sess.get(cs_url, headers=HEADERS_JSON, timeout=15).status_code == 200
            if not cs_exists:
                cs_xml = f"""<coverageStore>
                  <name>{store_name}</name>
                  <workspace>{WORKSPACE}</workspace>
                  <enabled>true</enabled>
                  <type>GeoTIFF</type>
                  <url>file:{remote_rel_path}</url>
                </coverageStore>"""
                cs_res = sess.post(
                    f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/coveragestores",
                    data=cs_xml,
                    headers=HEADERS_XML,
                    timeout=30,
                )
                if cs_res.status_code not in (200, 201):
                    print(f"  ❌ Échec CoverageStore '{store_name}' : {cs_res.status_code} - {cs_res.text[:150]}")
                    return False

            # 3. Publier la Coverage (nativeName = store_name car le fichier s'appelle {store_name}.tif)
            cov_check = sess.get(
                f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/coveragestores/{store_name}/coverages/{store_name}.json",
                headers=HEADERS_JSON,
                timeout=15,
            )
            if cov_check.status_code != 200:
                cov_xml = f"<coverage><name>{store_name}</name><nativeName>{store_name}</nativeName><enabled>true</enabled></coverage>"
                cov_res = sess.post(
                    f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/coveragestores/{store_name}/coverages",
                    data=cov_xml,
                    headers=HEADERS_XML,
                    timeout=30,
                )
                if cov_res.status_code not in (200, 201):
                    print(f"  ❌ Échec Coverage '{store_name}' : {cov_res.status_code} - {cov_res.text[:150]}")
                    return False

            _configure_published_layer(sess, store_name, default_style, categorical=categorical)
            return True

        # Fallback: file.geotiff classique
        url = f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/coveragestores/{store_name}/file.geotiff?configure=first&coverageName={store_name}"
        with open(file_path, "rb") as f:
            res = sess.put(url, data=f, headers={"Content-Type": "image/tiff"}, timeout=120)
        if res.status_code in (200, 201):
            _configure_published_layer(sess, store_name, default_style, categorical=categorical)
            return True
        print(f"  ❌ Échec publication '{store_name}' : Code {res.status_code} - {res.text[:150]}")
        return False
    except Exception as e:
        print(f"  ❌ Erreur pendant l'envoi du raster '{store_name}' : {e}")
        return False


def _publish_batch(tasks: list[tuple[Path, str, str, str]], label: str, workers: int = 4) -> int:
    """Publie un lot de rasters en parallèle avec affichage de progression."""
    total = len(tasks)
    if total == 0:
        print(f"  ✓ {label} : aucune nouvelle couche à publier.")
        return 0

    print(f"→ Publication de {total} couche(s) '{label}' ({workers} workers)...")
    published = 0
    failed = 0

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(publish_geotiff, tif, store_name, style, category): store_name
            for tif, store_name, style, category in tasks
        }
        for idx, fut in enumerate(as_completed(futures), start=1):
            store_name = futures[fut]
            try:
                ok = fut.result()
            except Exception as exc:
                ok = False
                print(f"  ❌ Exception sur '{store_name}': {exc}")
            if ok:
                published += 1
            else:
                failed += 1
            if idx % 50 == 0 or idx == total:
                print(f"  ... {label}: {idx}/{total} traités ({published} OK, {failed} échec(s))")

    return published


def export_precipitation_geopackage(output_path: Path = GPKG_EXPORT_PATH) -> Path:
    """
    Exporte la base PostgreSQL (communes, precipitation, correlation_ndvi_chirps,
    relation_ndvi_chirps_mensuelle) dans un GeoPackage spatial avec vues SQLite
    prêtes pour GeoServer.
    """
    import geopandas as gpd
    import pandas as pd
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine.url import URL

    db_url = URL.create(
        "postgresql",
        username=os.getenv("DYNATSIMO_DBUSER", "postgres"),
        password=os.getenv("DYNATSIMO_DBPASSWORD", "admin"),
        host=os.getenv("DYNATSIMO_DBHOST", "localhost"),
        port=int(os.getenv("DYNATSIMO_DBPORT", "5432")),
        database=os.getenv("DYNATSIMO_DBNAME", "precipitation"),
    )
    engine = create_engine(db_url)
    communes_table = os.getenv("DYNATSIMO_COMMUNES_TABLE", "public.communes")
    geom_col = os.getenv("DYNATSIMO_GEOM_COLUMN", "geom")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()

    print(f"→ Lecture des tables PostgreSQL ({os.getenv('DYNATSIMO_DBNAME', 'precipitation')})...")
    communes = gpd.read_postgis(
        f'SELECT gid, adm3_pcode, adm3_en, adm2_pcode, adm2_en, adm1_pcode, adm1_en, {geom_col} FROM {communes_table} WHERE {geom_col} IS NOT NULL',
        engine,
        geom_col=geom_col,
    )
    communes["adm3_pcode"] = communes["adm3_pcode"].astype(str).str.strip().str.upper()
    if communes.crs is None:
        communes = communes.set_crs("EPSG:4326")
    elif communes.crs.to_epsg() != 4326:
        communes = communes.to_crs(epsg=4326)
    communes.to_file(output_path, layer="communes", driver="GPKG")
    print(f"  ✓ Table 'communes' : {len(communes)} communes exportées.")

    precip_df = pd.read_sql(
        'SELECT "Commune_Id" AS commune_id, "Year" AS year, "Month" AS month, "Precip" AS precip FROM public.precipitation',
        engine,
    )
    precip_df["commune_id"] = precip_df["commune_id"].astype(str).str.strip().str.upper()
    precip_df["date_"] = pd.to_datetime(
        precip_df["year"].astype(str) + "-" + precip_df["month"].astype(str).str.zfill(2) + "-01"
    )
    gpd.GeoDataFrame(precip_df).to_file(output_path, layer="precipitation", driver="GPKG")
    print(f"  ✓ Table 'precipitation' : {len(precip_df):,} relevés exportés.")

    # Agrégation annuelle par commune
    annual_df = (
        precip_df.groupby(["commune_id", "year"], as_index=False)
        .agg(precip_annuelle=("precip", "sum"), nb_mois=("precip", "count"))
    )
    annual_df["precip_annuelle"] = annual_df["precip_annuelle"].round(2)
    annual_df["date_"] = pd.to_datetime(annual_df["year"].astype(str) + "-01-01")
    gpd.GeoDataFrame(annual_df).to_file(output_path, layer="precipitation_annuelle", driver="GPKG")
    print(f"  ✓ Table 'precipitation_annuelle' : {len(annual_df):,} bilans annuels exportés.")

    # Tables relation NDVI-CHIRPS si présentes
    with engine.connect() as conn:
        has_corr = conn.execute(text("SELECT to_regclass('public.correlation_ndvi_chirps')")).scalar() is not None
        has_rel = conn.execute(text("SELECT to_regclass('public.relation_ndvi_chirps_mensuelle')")).scalar() is not None

    if has_corr:
        corr_df = pd.read_sql("SELECT * FROM public.correlation_ndvi_chirps", engine)
        if "date_mise_a_jour" in corr_df.columns:
            corr_df["date_mise_a_jour"] = corr_df["date_mise_a_jour"].astype(str)
        corr_df["commune_id"] = corr_df["commune_id"].astype(str).str.strip().str.upper()
        gpd.GeoDataFrame(corr_df).to_file(output_path, layer="correlation_ndvi_chirps", driver="GPKG")
        print(f"  ✓ Table 'correlation_ndvi_chirps' : {len(corr_df)} lignes exportées.")

    if has_rel:
        rel_df = pd.read_sql("SELECT * FROM public.relation_ndvi_chirps_mensuelle", engine)
        rel_df["commune_id"] = rel_df["commune_id"].astype(str).str.strip().str.upper()
        rel_df["date_"] = pd.to_datetime(
            rel_df["annee"].astype(str) + "-" + rel_df["mois"].astype(str).str.zfill(2) + "-01"
        )
        gpd.GeoDataFrame(rel_df).to_file(output_path, layer="relation_ndvi_chirps_mensuelle", driver="GPKG")
        print(f"  ✓ Table 'relation_ndvi_chirps_mensuelle' : {len(rel_df):,} lignes exportées.")

    # Index SQLite + Vues spatiales GeoPackage
    conn = sqlite3.connect(output_path)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_communes_pcode ON communes(adm3_pcode)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_precip_cid ON precipitation(commune_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_precip_date ON precipitation(date_)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_precip_ym ON precipitation(year, month)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_annual_cid ON precipitation_annuelle(commune_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_annual_date ON precipitation_annuelle(date_)")

    meta_row = conn.execute(
        "SELECT last_change, min_x, min_y, max_x, max_y, srs_id FROM gpkg_contents WHERE table_name='communes'"
    ).fetchone()
    gcol_row = conn.execute(
        "SELECT column_name, geometry_type_name, srs_id, z, m FROM gpkg_geometry_columns WHERE table_name='communes'"
    ).fetchone()

    def _register_view(view_name: str, description: str, select_sql: str):
        conn.execute(f"DROP VIEW IF EXISTS {view_name}")
        conn.execute(f"CREATE VIEW {view_name} AS {select_sql}")
        conn.execute("DELETE FROM gpkg_geometry_columns WHERE table_name = ?", (view_name,))
        conn.execute("DELETE FROM gpkg_contents WHERE table_name = ?", (view_name,))
        conn.execute(
            "INSERT INTO gpkg_contents (table_name, data_type, identifier, description, last_change, min_x, min_y, max_x, max_y, srs_id) VALUES (?, 'features', ?, ?, ?, ?, ?, ?, ?, ?)",
            (view_name, view_name, description, *meta_row),
        )
        conn.execute(
            "INSERT INTO gpkg_geometry_columns (table_name, column_name, geometry_type_name, srs_id, z, m) VALUES (?, ?, ?, ?, ?, ?)",
            (view_name, *gcol_row),
        )

    _register_view(
        "precipitation_communes",
        "Précipitations mensuelles CHIRPS par commune (Androy, Anosy, Atsimo-Andrefana)",
        """
        SELECT p.fid AS fid, c.geom AS geom, c.adm3_pcode AS commune_id, c.adm3_en AS commune,
               c.adm2_en AS district, c.adm1_en AS region, p.year, p.month, p.date_, p.precip
        FROM precipitation p
        JOIN communes c ON c.adm3_pcode = p.commune_id
        """,
    )
    _register_view(
        "precipitation_annuelle_communes",
        "Précipitations annuelles cumulées par commune (1981-2026)",
        """
        SELECT a.fid AS fid, c.geom AS geom, c.adm3_pcode AS commune_id, c.adm3_en AS commune,
               c.adm2_en AS district, c.adm1_en AS region, a.year, a.date_, a.precip_annuelle, a.nb_mois
        FROM precipitation_annuelle a
        JOIN communes c ON c.adm3_pcode = a.commune_id
        """,
    )
    if has_corr:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_corr_cid ON correlation_ndvi_chirps(commune_id)")
        _register_view(
            "correlation_ndvi_chirps_communes",
            "Corrélations NDVI vs CHIRPS par commune",
            """
            SELECT r.fid AS fid, c.geom AS geom, r.commune_id, r.commune_nom, r.district, r.region,
                   r.r_lag0, r.r_lag1, r.r_lag2, r.r_lag3, r.delai_optimal_mois, r.r_max,
                   r.r2_pourcent, r.sensibilite_pente, r.statut_dependance, r.nb_mois_analyses,
                   r.periode_debut, r.periode_fin
            FROM correlation_ndvi_chirps r
            JOIN communes c ON c.adm3_pcode = r.commune_id
            """,
        )
    if has_rel:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rel_cid ON relation_ndvi_chirps_mensuelle(commune_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rel_date ON relation_ndvi_chirps_mensuelle(date_)")
        _register_view(
            "relation_ndvi_chirps_mensuelle_communes",
            "Relation mensuelle NDVI-CHIRPS par commune",
            """
            SELECT r.fid AS fid, c.geom AS geom, r.commune_id, c.adm3_en AS commune,
                   c.adm2_en AS district, c.adm1_en AS region, r.annee, r.mois, r.date_,
                   r.saison, r.precip_mm, r.ndvi, r.ndvi_reference, r.anomalie_precip_mm,
                   r.anomalie_ndvi, r.classe_relation
            FROM relation_ndvi_chirps_mensuelle r
            JOIN communes c ON c.adm3_pcode = r.commune_id
            """,
        )

    conn.commit()
    conn.close()
    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"✓ GeoPackage généré : {output_path} ({size_mb:.2f} MB)")
    return output_path


def sync_precipitation_db(force_rebuild: bool = True) -> bool:
    """
    Exporte la base PostgreSQL 'precipitation' vers GeoPackage, la téléverse dans GeoServer
    et publie toutes les couches vectorielles (avec dimension TIME et styles SLD).
    """
    print("\n" + "-" * 75)
    print("🐘 INTÉGRATION DE LA BASE DE DONNÉES DE PRÉCIPITATION DANS GEOSERVER")
    print("-" * 75)

    try:
        gpkg_path = export_precipitation_geopackage() if (force_rebuild or not GPKG_EXPORT_PATH.exists()) else GPKG_EXPORT_PATH
    except Exception as e:
        print(f"❌ Échec lors de l'export PostgreSQL -> GeoPackage : {e}")
        return False

    sess = _get_session()
    ensure_style("style_communes_dynatsimo", SLD_COMMUNES, update_existing=True)
    ensure_style("style_precipitation_communes", SLD_PRECIP_MENSUELLE, update_existing=True)
    ensure_style("style_precipitation_annuelle", SLD_PRECIP_ANNUELLE, update_existing=True)
    ensure_style("style_correlation_communes", SLD_CORR_COMMUNES, update_existing=True)

    remote_rel_path = f"data/{WORKSPACE}/dynatsimo_precipitation.gpkg"
    store_name = "dynatsimo_precipitation_db"

    print(f"→ Téléversement de {gpkg_path.name} vers GeoServer ({remote_rel_path})...")
    with open(gpkg_path, "rb") as f:
        res_put = sess.put(
            f"{GEOSERVER_URL}/rest/resource/{remote_rel_path}",
            data=f,
            headers={"Content-Type": "application/geopackage+sqlite3"},
            timeout=180,
        )
    if res_put.status_code not in (200, 201):
        print(f"❌ Échec du téléversement GeoPackage : {res_put.status_code} - {res_put.text[:200]}")
        return False
    print("✓ GeoPackage téléversé dans GeoServer.")

    # Créer ou vérifier le DataStore GeoPackage
    ds_url = f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/datastores/{store_name}.json"
    if sess.get(ds_url, headers=HEADERS_JSON, timeout=15).status_code == 404:
        ds_xml = f"""<dataStore>
          <name>{store_name}</name>
          <enabled>true</enabled>
          <connectionParameters>
            <entry key="database">file:{remote_rel_path}</entry>
            <entry key="dbtype">geopkg</entry>
            <entry key="read_only">true</entry>
            <entry key="namespace">{NAMESPACE_URI}</entry>
          </connectionParameters>
        </dataStore>"""
        ds_res = sess.post(
            f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/datastores",
            data=ds_xml,
            headers=HEADERS_XML,
            timeout=30,
        )
        if ds_res.status_code not in (200, 201):
            print(f"❌ Échec création DataStore '{store_name}' : {ds_res.status_code} - {ds_res.text[:200]}")
            return False
        print(f"✓ DataStore '{store_name}' créé.")
    else:
        print(f"✓ DataStore '{store_name}' actif (rechargement du pool).")
        sess.post(f"{GEOSERVER_URL}/rest/reset", timeout=30)

    # Liste des couches disponibles dans le GeoPackage
    avail_res = sess.get(
        f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/datastores/{store_name}/featuretypes.json?list=available",
        headers=HEADERS_JSON,
        timeout=20,
    )
    available = set()
    if avail_res.status_code == 200:
        avail_list = avail_res.json().get("list", {}).get("string", [])
        if isinstance(avail_list, list):
            available = set(avail_list)

    layers_config = [
        ("communes", "Communes du Grand Sud de Madagascar (242 communes)", "style_communes_dynatsimo", False),
        ("precipitation_communes", "Précipitations mensuelles CHIRPS par commune (1981-2026)", "style_precipitation_communes", True),
        ("precipitation_annuelle_communes", "Précipitations annuelles par commune (1981-2026)", "style_precipitation_annuelle", True),
        ("correlation_ndvi_chirps_communes", "Corrélation NDVI vs CHIRPS par commune", "style_correlation_communes", False),
        ("relation_ndvi_chirps_mensuelle_communes", "Relation mensuelle NDVI-CHIRPS par commune", "style_communes_dynatsimo", True),
    ]

    for ft_name, title, style_name, has_time in layers_config:
        ft_url = f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/datastores/{store_name}/featuretypes/{ft_name}.json"
        ft_exists = sess.get(ft_url, headers=HEADERS_JSON, timeout=15).status_code == 200
        if not ft_exists and ft_name not in available:
            continue

        if not ft_exists:
            create_xml = f"<featureType><name>{ft_name}</name><title>{title}</title><enabled>true</enabled></featureType>"
            r_ft = sess.post(
                f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/datastores/{store_name}/featuretypes",
                data=create_xml,
                headers=HEADERS_XML,
                timeout=30,
            )
            if r_ft.status_code not in (200, 201):
                print(f"  ⚠ Erreur publication '{ft_name}' : {r_ft.status_code} - {r_ft.text[:150]}")
                continue

        if has_time:
            time_xml = f"""<featureType>
              <title>{title}</title>
              <metadata>
                <entry key="time">
                  <dimensionInfo>
                    <enabled>true</enabled>
                    <attribute>date_</attribute>
                    <presentation>LIST</presentation>
                    <units>ISO8601</units>
                    <defaultValue><strategy>MAXIMUM</strategy></defaultValue>
                  </dimensionInfo>
                </entry>
              </metadata>
            </featureType>"""
            sess.put(
                f"{GEOSERVER_URL}/rest/workspaces/{WORKSPACE}/datastores/{store_name}/featuretypes/{ft_name}.xml",
                data=time_xml,
                headers=HEADERS_XML,
                timeout=20,
            )

        layer_payload = f"""<layer>
          <defaultStyle>
            <name>{WORKSPACE}:{style_name}</name>
            <workspace>{WORKSPACE}</workspace>
          </defaultStyle>
          <opaque>false</opaque>
        </layer>"""
        sess.put(f"{GEOSERVER_URL}/rest/layers/{WORKSPACE}:{ft_name}.xml", data=layer_payload, headers=HEADERS_XML, timeout=20)
        print(f"  ✓ Couche BDD publiée : {WORKSPACE}:{ft_name} (Style: {style_name}{', TIME activé' if has_time else ''})")

    return True


def sync_geoserver(
    max_recent: int | None = None,
    sync_rasters: bool = True,
    sync_db: bool = True,
    workers: int = 4,
) -> bool:
    """
    Synchronise la base de données de précipitation et tous les rasters CHIRPS,
    Isohyètes, NDVI MODIS et NDVI-CHIRPS vers GeoServer.
    """
    print("\n" + "=" * 75)
    print("🌍 DYNATSIMO — SYNCHRONISATION COMPLÈTE VERS GEOSERVER")
    print("=" * 75)

    if not test_connection():
        print("⚠ Impossible d'exécuter la synchronisation GeoServer (serveur non accessible).")
        return False

    ensure_workspace()

    if sync_db:
        sync_precipitation_db(force_rebuild=True)

    if not sync_rasters:
        return True

    ensure_style("chirps_style", SLD_CHIRPS)
    ensure_style("ndvi_6classes_style", SLD_NDVI_6CLASSES)
    ensure_style("style_relation_ndvi_chirps_5classes", SLD_RELATION_5CLASSES)
    ensure_style("style_correlation_ndvi_chirps", SLD_CORRELATION)
    ensure_style("style_pvalue_significativite", SLD_PVALUE)
    ensure_style("style_lag_optimal", SLD_LAG)
    ensure_style("style_regression_slope", SLD_SLOPE)

    existing_stores = get_existing_coveragestores()
    print(f"\nℹ Couches raster GeoServer actuellement publiées : {len(existing_stores)}")

    published_count = 0

    # 1. Traitement CHIRPS
    chirps_files = sorted(CHIRPS_DIR.glob("chirps-v2.0.*.*.tif"))
    if not chirps_files:
        chirps_files = sorted(CHIRPS_DIR.glob("chirps-v2.0.*.tif"))

    print(f"\n📂 Détection des rasters CHIRPS ({len(chirps_files)} fichiers trouvés)...")
    to_publish_chirps = []
    for tif in chirps_files:
        match = re.search(r"chirps-v2\.0\.(\d{4})\.(\d{2})\.tif", tif.name)
        if match:
            year, month = match.groups()
            store_name = f"chirps_{year}_{month}"
            if store_name not in existing_stores:
                to_publish_chirps.append((tif, store_name, "chirps_style", "chirps"))

    if max_recent:
        to_publish_chirps = to_publish_chirps[-max_recent:]
    published_count += _publish_batch(to_publish_chirps, "CHIRPS", workers=workers)

    # 2. Traitement Isohyètes CHIRPS
    if ISOHYETES_DIR.exists():
        iso_files = sorted(ISOHYETES_DIR.glob("isohyetes_*.tif"))
        print(f"\n📂 Détection des rasters Isohyètes ({len(iso_files)} fichiers trouvés)...")
        to_publish_iso = []
        for tif in iso_files:
            store_name = tif.stem.lower()
            if store_name not in existing_stores:
                to_publish_iso.append((tif, store_name, "chirps_style", "isohyetes"))
        if max_recent:
            to_publish_iso = to_publish_iso[-max_recent:]
        published_count += _publish_batch(to_publish_iso, "Isohyètes", workers=workers)

    # 3. Traitement NDVI MODIS
    ndvi_raw_files = sorted([f for f in MODIS_DIR.rglob("*.tif") if "RESULTATS_6_CLASSES" not in f.parts])
    classified_dir = MODIS_DIR / "RESULTATS_6_CLASSES"
    ndvi_6c_files = sorted(classified_dir.rglob("*.tif")) if classified_dir.exists() else []

    print(f"\n📂 Détection des rasters NDVI MODIS ({len(ndvi_raw_files)} bruts, {len(ndvi_6c_files)} classifiés)...")
    to_publish_ndvi = []
    target_ndvi_files = ndvi_6c_files if ndvi_6c_files else ndvi_raw_files
    for tif in target_ndvi_files:
        match = re.search(r"(\d{4})_(\d{2})", tif.name)
        if match:
            year, month = match.groups()
            store_name = f"ndvi_modis_{year}_{month}"
            if store_name not in existing_stores:
                to_publish_ndvi.append((tif, store_name, "ndvi_6classes_style", "ndvi_modis"))

    if max_recent:
        to_publish_ndvi = to_publish_ndvi[-max_recent:]
    published_count += _publish_batch(to_publish_ndvi, "NDVI MODIS", workers=workers)

    # 4. Traitement des Rasters de Relation NDVI-CHIRPS
    if NDVI_CHIRPS_DIR.exists():
        ndvi_chirps_files = sorted(NDVI_CHIRPS_DIR.rglob("*.tif"))
        if ndvi_chirps_files:
            print(f"\n📂 Détection des rasters NDVI-CHIRPS ({len(ndvi_chirps_files)} fichiers trouvés)...")
            style_mapping = {
                "correlation": "style_correlation_ndvi_chirps",
                "r_squared": "style_correlation_ndvi_chirps",
                "pvalue": "style_pvalue_significativite",
                "lag_optimal": "style_lag_optimal",
                "regression": "style_regression_slope",
            }
            to_publish_rel = []
            for tif in ndvi_chirps_files:
                store_name = tif.stem.lower()
                if store_name not in existing_stores:
                    matched_style = "style_relation_ndvi_chirps_5classes"
                    for kw, st in style_mapping.items():
                        if kw in store_name:
                            matched_style = st
                            break
                    to_publish_rel.append((tif, store_name, matched_style, "ndvi_chirps"))

            if max_recent:
                to_publish_rel = to_publish_rel[-max_recent:]
            published_count += _publish_batch(to_publish_rel, "NDVI-CHIRPS", workers=workers)

    print("\n" + "=" * 75)
    print(f"✨ SYNCHRONISATION GEOSERVER TERMINÉE : {published_count} nouvelle(s) couche(s) raster publiée(s).")
    print("=" * 75 + "\n")
    return True


def main():
    parser = argparse.ArgumentParser(description="Synchronisation GeoServer DYNATSIMO")
    parser.add_argument("--test", action="store_true", help="Tester la connexion GeoServer")
    parser.add_argument("--recent", type=int, default=None, help="Nombre de rasters récents à publier")
    parser.add_argument("--db-only", action="store_true", help="Synchroniser uniquement la base PostgreSQL (GeoPackage)")
    parser.add_argument("--rasters-only", action="store_true", help="Synchroniser uniquement les rasters")
    parser.add_argument("--workers", type=int, default=4, help="Nombre de workers parallèles pour l'envoi des rasters")
    args = parser.parse_args()

    if args.test:
        success = test_connection()
        sys.exit(0 if success else 1)

    sync_rasters = not args.db_only
    sync_db = not args.rasters_only
    success = sync_geoserver(
        max_recent=args.recent,
        sync_rasters=sync_rasters,
        sync_db=sync_db,
        workers=args.workers,
    )
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
