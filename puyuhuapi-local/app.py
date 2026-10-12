#!/usr/bin/env python3
"""
Puyuhuapi Lodge & Spa · Animaciones — versión local (sin internet).

Usa solo la biblioteca estándar de Python 3.8+. Al ejecutarlo:
  - guarda los datos en  datos/puyuhuapi.db  (SQLite),
  - hace un respaldo diario en  respaldos/,
  - abre la app en el navegador (http://localhost:8765),
  - y la deja disponible para otros equipos conectados a la misma red WiFi.

Para traer los datos desde la versión de Google: descarga la Planilla como
Excel (Archivo > Descargar > Microsoft Excel), deja el archivo en esta carpeta
con el nombre  importar.xlsx  y abre la app.
"""
import datetime
import glob
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import sys
import threading
import time
import unicodedata
import webbrowser
import zipfile
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

PUERTO = 8765
BASE = os.path.dirname(os.path.abspath(__file__))
DIR_DATOS = os.path.join(BASE, 'datos')
DIR_RESPALDOS = os.path.join(BASE, 'respaldos')
DIR_INFORMES = os.path.join(BASE, 'informes')
DB = os.path.join(DIR_DATOS, 'puyuhuapi.db')
INDEX = os.path.join(BASE, 'web', 'index.html')

TABLAS = {
    'Config':      ['id', 'valor'],
    'Guias':       ['id', 'nombre', 'telefono', 'pin', 'color', 'activo', 'notas', 'rol'],
    'TiposTurno':  ['id', 'nombre', 'inicio', 'fin', 'color', 'esLibre'],
    'Turnos':      ['id', 'fecha', 'guiaId', 'tipoId', 'nota'],
    'Actividades': ['id', 'nombre', 'categoria', 'duracion', 'dificultad', 'longitud', 'capacidad', 'recursoId',
                    'descripcion', 'incluye', 'implementos', 'checklist', 'color', 'activo', 'precio', 'precioTipo'],
    'Implementos': ['id', 'nombre', 'cantidad', 'notas'],
    'Recursos':    ['id', 'nombre', 'tipo', 'capacidad', 'notas'],
    'Huespedes':   ['id', 'nombre', 'habitacion', 'llegada', 'salida', 'pax', 'idioma', 'telefono',
                    'restricciones', 'salud', 'tallas', 'notas'],
    'Excursiones': ['id', 'fecha', 'inicio', 'fin', 'actividadId', 'guias', 'recursoId', 'pasajeros', 'estado',
                    'checklist', 'notas', 'actualizadoPor', 'actualizado', 'precio', 'precioTipo'],
}
EDITABLE_GUIA = ['Excursiones', 'Huespedes']
SESION_DIAS = 30
HISTORIAL_DIAS = 730

BLOQUEO = threading.RLock()


class ErrorApp(Exception):
    pass


# ───────────────────────── Base de datos ─────────────────────────

def conectar():
    con = sqlite3.connect(DB, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def preparar_db():
    for d in (DIR_DATOS, DIR_RESPALDOS, DIR_INFORMES):
        os.makedirs(d, exist_ok=True)
    with conectar() as con:
        con.execute('CREATE TABLE IF NOT EXISTS filas (orden INTEGER PRIMARY KEY AUTOINCREMENT, '
                    'tabla TEXT NOT NULL, id TEXT NOT NULL, datos TEXT NOT NULL, UNIQUE(tabla, id))')
        con.execute('CREATE TABLE IF NOT EXISTS sesiones (token TEXT PRIMARY KEY, guia_id TEXT, exp REAL)')


def leer(tabla):
    with conectar() as con:
        filas = con.execute('SELECT datos FROM filas WHERE tabla=? ORDER BY orden', (tabla,)).fetchall()
    return [json.loads(f['datos']) for f in filas]


def texto(v):
    if v is None:
        return ''
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def nuevo_id():
    return format(int(time.time() * 1000), 'x') + secrets.token_hex(2)


def escribir(tabla, obj, con=None):
    """Crea o actualiza una fila. Los campos que no vienen se conservan."""
    propia = con is None
    con = con or conectar()
    try:
        if not obj.get('id'):
            obj['id'] = nuevo_id()
        fila = con.execute('SELECT datos FROM filas WHERE tabla=? AND id=?', (tabla, str(obj['id']))).fetchone()
        actual = json.loads(fila['datos']) if fila else {}
        res = dict(actual)
        for c in TABLAS[tabla]:
            res[c] = texto(obj[c]) if c in obj else texto(actual.get(c, ''))
        datos = json.dumps(res, ensure_ascii=False)
        if fila:
            con.execute('UPDATE filas SET datos=? WHERE tabla=? AND id=?', (datos, tabla, res['id']))
        else:
            con.execute('INSERT INTO filas (tabla, id, datos) VALUES (?,?,?)', (tabla, res['id'], datos))
        if propia:
            con.commit()
        return res
    finally:
        if propia:
            con.close()


def borrar(tabla, id_, con=None):
    propia = con is None
    con = con or conectar()
    try:
        con.execute('DELETE FROM filas WHERE tabla=? AND id=?', (tabla, str(id_)))
        if propia:
            con.commit()
    finally:
        if propia:
            con.close()


def config(clave):
    c = [x for x in leer('Config') if x.get('id') == clave]
    return c[0].get('valor', '') if c else ''


def hoy_menos(dias):
    return (datetime.date.today() - datetime.timedelta(days=dias)).isoformat()


def normal(t):
    t = unicodedata.normalize('NFD', str(t or '').lower())
    t = ''.join(ch for ch in t if unicodedata.category(ch) != 'Mn')
    return re.sub(r'\s+', ' ', t).strip()


def jefe():
    g = [x for x in leer('Guias') if x.get('rol') == 'jefe']
    return g[0] if g else {}


def migrar():
    gs = leer('Guias')
    if any(g.get('rol') == 'jefe' for g in gs):
        return
    with BLOQUEO:
        escribir('Guias', {'id': 'jefe', 'nombre': 'Matias Abarca', 'telefono': '', 'pin': config('PIN_JEFE') or '1234',
                           'color': '#1f5f55', 'activo': 'si', 'notas': '', 'rol': 'jefe'})


# ───────────────────────── Sesiones ─────────────────────────

def crear_sesion(guia_id):
    token = secrets.token_hex(16)
    with conectar() as con:
        con.execute('DELETE FROM sesiones WHERE exp < ?', (time.time(),))
        con.execute('INSERT INTO sesiones VALUES (?,?,?)', (token, guia_id, time.time() + SESION_DIAS * 86400))
    s = sesion(token)
    s['token'] = token
    return s


def sesion(token):
    with conectar() as con:
        f = con.execute('SELECT guia_id, exp FROM sesiones WHERE token=?', (str(token or ''),)).fetchone()
    if not f or f['exp'] < time.time():
        raise ErrorApp('SESION')
    g = [x for x in leer('Guias') if x.get('id') == f['guia_id']]
    if not g or g[0].get('activo') == 'no':
        raise ErrorApp('SESION')
    g = g[0]
    return {'rol': 'jefe' if g.get('rol') == 'jefe' else 'guia', 'guiaId': g['id'], 'nombre': g.get('nombre', '')}


# ───────────────────────── API (mismas funciones que la versión Google) ─────────────────────────

def listaAcceso():
    migrar()
    gs = sorted([g for g in leer('Guias') if g.get('activo') != 'no'], key=lambda g: normal(g.get('nombre')))
    return {'lodge': config('LODGE') or 'Puyuhuapi Lodge & Spa',
            'guias': [{'id': g['id'], 'nombre': g.get('nombre', '')} for g in gs]}


def login(quien, pin):
    migrar()
    pin = str(pin or '').strip()
    if quien == 'jefe':
        quien = jefe().get('id')
    g = [x for x in leer('Guias') if x.get('id') == quien and x.get('activo') != 'no']
    if not g or not g[0].get('pin') or g[0]['pin'] != pin:
        raise ErrorApp('PIN incorrecto')
    return crear_sesion(g[0]['id'])


def salir(token):
    with conectar() as con:
        con.execute('DELETE FROM sesiones WHERE token=?', (str(token or ''),))
    return True


def cargar(token):
    s = sesion(token)
    desde = hoy_menos(HISTORIAL_DIAS)
    d = {t: leer(t) for t in TABLAS}
    d['Excursiones'] = [e for e in d['Excursiones'] if not e.get('fecha') or e['fecha'] >= desde]
    d['Turnos'] = [e for e in d['Turnos'] if not e.get('fecha') or e['fecha'] >= desde]
    d['Huespedes'] = [h for h in d['Huespedes'] if not h.get('salida') or h['salida'] >= desde]
    d['Config'] = [c for c in d['Config'] if c.get('id') != 'PIN_JEFE']
    if s['rol'] != 'jefe':
        for g in d['Guias']:
            g.pop('pin', None)
    return {'me': s, 'datos': d}


def guardar(token, tabla, obj):
    s = sesion(token)
    if tabla not in TABLAS or tabla == 'Config':
        raise ErrorApp('Tabla no válida')
    if s['rol'] != 'jefe' and tabla not in EDITABLE_GUIA:
        raise ErrorApp('No tienes permiso para hacer esto')
    obj = dict(obj or {})
    if tabla == 'Excursiones':
        obj['actualizadoPor'] = s['nombre']
        obj['actualizado'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    if tabla == 'Guias':
        otros = [g for g in leer('Guias') if g.get('rol') == 'jefe' and g.get('activo') != 'no' and g.get('id') != obj.get('id')]
        if not otros and (obj.get('rol') != 'jefe' or obj.get('activo') == 'no'):
            raise ErrorApp('Debe quedar al menos una persona con permiso de administrador')
    with BLOQUEO:
        con = conectar()
        try:
            nuevos = resolver_pasajeros(obj, con) if tabla == 'Excursiones' else []
            res = escribir(tabla, obj, con)
            con.commit()
        finally:
            con.close()
    if nuevos:
        res['_nuevosHuespedes'] = nuevos
    return res


def resolver_pasajeros(obj, con):
    """Cada pasajero escrito en una excursión queda en Huéspedes (se enlaza si ya existe)."""
    try:
        pax = obj.get('pasajeros') or []
        if isinstance(pax, str):
            pax = json.loads(pax or '[]')
    except ValueError:
        pax = []
    nuevos, hs = [], None
    for p in pax:
        hab = str(p.get('hab') or '').strip()
        if p.get('h') or not p.get('nombre'):
            p.pop('hab', None)
            continue
        if hs is None:
            hs = [json.loads(f['datos']) for f in con.execute("SELECT datos FROM filas WHERE tabla='Huespedes' ORDER BY orden")]
        n = normal(p['nombre'])
        h = next((x for x in hs if normal(x.get('nombre')) == n and (not hab or not x.get('habitacion') or x.get('habitacion') == hab)), None)
        if not h:
            h = escribir('Huespedes', {'id': '', 'nombre': str(p['nombre']).strip(), 'habitacion': hab, 'pax': p.get('pax') or 1}, con)
            hs.append(h)
            nuevos.append(h)
        elif hab and not h.get('habitacion'):
            h = escribir('Huespedes', {'id': h['id'], 'habitacion': hab}, con)
        p['h'] = h['id']
        p.pop('nombre', None)
        p.pop('hab', None)
    obj['pasajeros'] = json.dumps(pax, ensure_ascii=False)
    return nuevos


def eliminar(token, tabla, id_):
    s = sesion(token)
    if s['rol'] != 'jefe':
        raise ErrorApp('No tienes permiso para hacer esto')
    if tabla not in TABLAS or tabla == 'Config':
        raise ErrorApp('Tabla no válida')
    if tabla == 'Guias' and id_ == s['guiaId']:
        raise ErrorApp('No puedes eliminar tu propio perfil')
    with BLOQUEO:
        con = conectar()
        try:
            borrar(tabla, id_, con)
            if tabla == 'Guias':
                for t in [json.loads(f['datos']) for f in con.execute("SELECT datos FROM filas WHERE tabla='Turnos'")]:
                    if t.get('guiaId') == id_:
                        borrar('Turnos', t['id'], con)
            con.commit()
        finally:
            con.close()
    return True


def guardarTurnos(token, lista):
    s = sesion(token)
    if s['rol'] != 'jefe':
        raise ErrorApp('No tienes permiso para hacer esto')
    with BLOQUEO:
        con = conectar()
        try:
            existentes = {(t.get('fecha'), t.get('guiaId')): t for t in
                          [json.loads(f['datos']) for f in con.execute("SELECT datos FROM filas WHERE tabla='Turnos'")]}
            for it in lista or []:
                prev = existentes.get((it.get('fecha'), it.get('guiaId')))
                if not it.get('tipoId'):
                    if prev:
                        borrar('Turnos', prev['id'], con)
                        existentes.pop((it.get('fecha'), it.get('guiaId')), None)
                else:
                    o = escribir('Turnos', {'id': prev['id'] if prev else '', 'fecha': it.get('fecha'), 'guiaId': it.get('guiaId'),
                                            'tipoId': it.get('tipoId'), 'nota': it.get('nota') or ''}, con)
                    existentes[(o['fecha'], o['guiaId'])] = o
            con.commit()
        finally:
            con.close()
    desde = hoy_menos(HISTORIAL_DIAS)
    return [t for t in leer('Turnos') if not t.get('fecha') or t['fecha'] >= desde]


def guardarConfig(token, clave, valor):
    s = sesion(token)
    if s['rol'] != 'jefe':
        raise ErrorApp('No tienes permiso para hacer esto')
    valor = str(valor or '').strip()
    if clave == 'PIN_JEFE' and len(valor) < 4:
        raise ErrorApp('El PIN debe tener al menos 4 caracteres')
    with BLOQUEO:
        escribir('Config', {'id': clave, 'valor': valor})
    return True


# ───────────────────────── "PDF": páginas listas para imprimir ─────────────────────────

BARRA_IMPRIMIR = """<div class="no-print" style="position:sticky;top:0;background:#1f5f55;color:#fff;padding:10px 16px;
font:14px -apple-system,Arial,sans-serif;display:flex;gap:12px;align-items:center;z-index:9;margin:-24px -24px 16px">
<span style="flex:1">Para guardarlo como PDF: <b>Imprimir</b> y luego <b>Guardar como PDF</b> (abajo a la izquierda en el Mac).</span>
<button onclick="window.print()" style="font:inherit;padding:6px 14px;border:0;border-radius:6px;background:#fff;color:#1f5f55;cursor:pointer">🖨️ Imprimir / PDF</button></div>
<style>@media print{.no-print{display:none!important}} *{-webkit-print-color-adjust:exact;print-color-adjust:exact}</style>
<script>window.addEventListener('load',function(){setTimeout(function(){window.print()},400)})</script>"""


def guardar_informe(nombre, html):
    base = re.sub(r'[^\w\- áéíóúñÁÉÍÓÚÑ·]', '-', nombre).strip() or 'informe'
    archivo = base + ' ' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S') + '.html'
    with open(os.path.join(DIR_INFORMES, archivo), 'w', encoding='utf-8') as f:
        f.write(html)
    return {'url': '/informes/' + archivo, 'nombre': base + '.pdf', 'b64': '',
            'donde': 'Se abre una página lista para imprimir: elige “Guardar como PDF”. '
                     'También queda una copia en la carpeta “informes” de la app.'}


def generarPdf(token, titulo, html):
    s = sesion(token)
    if s['rol'] != 'jefe':
        raise ErrorApp('No tienes permiso para hacer esto')
    html = str(html)
    html = html.replace('<body>', '<body>' + BARRA_IMPRIMIR, 1) if '<body>' in html else BARRA_IMPRIMIR + html
    html = html.replace('<head>', '<head><title>' + esc(titulo) + '</title>', 1)
    return guardar_informe(titulo, html)


def esc(t):
    return (str(t).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;'))


def pdfTurnos(token, d):
    sesion(token)
    cab = d.get('cab') or []
    filas = d.get('filas') or []
    mensual = len(cab) > 12
    anchos = d.get('anchos') or []
    total = sum(anchos) or 1

    def celda(c, tag='td', cls=''):
        c = c if isinstance(c, dict) else {'t': c}
        st = 'background:%s;' % c['bg'] if c.get('bg') else ''
        if c.get('b'):
            st += 'font-weight:700;'
        return '<%s class="%s" style="%s">%s</%s>' % (tag, cls, st, esc(c.get('t', '')).replace('\n', '<br>'), tag)

    cols = ''.join('<col style="width:%.2f%%">' % (w * 100.0 / total) for w in anchos)
    head = ''.join(celda(c if isinstance(c, dict) else {'t': c, 'bg': '#1f5f55'}, 'th') for c in cab)
    cuerpo = ''.join('<tr>' + ''.join(celda(c, 'td', 'g' if i == 0 else '') for i, c in enumerate(f)) + '</tr>' for f in filas)
    pie = ''.join('<div style="%s">%s</div>' % (
        ('background:%s;' % p['bg'] if p.get('bg') else '') + ('font-weight:700;' if p.get('b') else '') +
        ('display:inline-block;padding:3px 10px;margin:2px 4px 2px 0;border-radius:4px;' if p.get('bg') else 'margin:6px 0 2px;'),
        esc(p.get('t', ''))) for p in (d.get('pie') or []))
    html = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>%s</title><style>
@page{size:landscape;margin:8mm}
body{font-family:-apple-system,Arial,sans-serif;color:#1c2a27;margin:24px}
h1{font-size:18px;color:#1f5f55;margin:0 0 2px}.sub{color:#63726e;margin:0 0 12px;font-size:12px}
table{width:100%%;border-collapse:collapse;table-layout:fixed}
th,td{border:1px solid #c9d3cf;padding:%s;text-align:center;vertical-align:middle;font-size:%s;line-height:1.25;overflow:hidden}
th{color:#fff;background:#1f5f55}td.g{text-align:left;font-weight:700}
.pie{margin-top:10px;font-size:11px}
</style></head><body>%s<h1>%s</h1><p class="sub">%s</p><table><colgroup>%s</colgroup><tr>%s</tr>%s</table><div class="pie">%s</div></body></html>""" % (
        esc(d.get('titulo', 'Turnos')), '3px 1px' if mensual else '6px 4px', '9px' if mensual else '11px',
        BARRA_IMPRIMIR, esc(d.get('titulo', '')), esc(d.get('subtitulo', '')), cols, head, cuerpo, pie)
    return guardar_informe(d.get('titulo', 'Turnos'), html)


API = {f.__name__: f for f in [listaAcceso, login, salir, cargar, guardar, eliminar, guardarTurnos,
                                guardarConfig, generarPdf, pdfTurnos]}


# ───────────────────────── Datos iniciales ─────────────────────────

def sembrar():
    con = conectar()
    try:
        if con.execute("SELECT COUNT(*) FROM filas").fetchone()[0]:
            return
        w = lambda t, o: escribir(t, o, con)
        w('Config', {'id': 'PIN_JEFE', 'valor': '1234'})
        w('Config', {'id': 'LODGE', 'valor': 'Puyuhuapi Lodge & Spa'})
        w('Guias', {'id': 'jefe', 'nombre': 'Matias Abarca', 'telefono': '', 'pin': '1234', 'color': '#1f5f55',
                    'activo': 'si', 'notas': '', 'rol': 'jefe'})
        for gid, n, pin, col in [('g1', 'Guía 1', '1111', '#2e7d6b'), ('g2', 'Guía 2', '2222', '#c2703d')]:
            w('Guias', {'id': gid, 'nombre': n, 'telefono': '', 'pin': pin, 'color': col, 'activo': 'si', 'notas': '', 'rol': ''})
        for t in [('tm', 'Mañana', '08:00', '16:00', '#d7ecff', ''), ('tt', 'Tarde', '13:00', '21:00', '#ffe6c7', ''),
                  ('tc', 'Completo', '08:00', '20:00', '#e3dcff', ''), ('tn', 'Tarde-noche', '16:00', '00:00', '#d4d9e8', ''),
                  ('tl', 'Libre', '', '', '#eeeeee', 'si')]:
            w('TiposTurno', dict(zip(['id', 'nombre', 'inicio', 'fin', 'color', 'esLibre'], t)))
        for i in [('kayak', 'Kayak', 8), ('paddle', 'Tabla paddle', 4), ('remo', 'Remo', 12), ('chaleco', 'Chaleco salvavidas', 16),
                  ('faldon', 'Faldón', 8), ('traje', 'Traje de goma', 4), ('bastones', 'Bastones (par)', 10),
                  ('botas', 'Botas de agua', 16), ('frontal', 'Linterna frontal', 10), ('capa', 'Capa de lluvia', 16)]:
            w('Implementos', {'id': i[0], 'nombre': i[1], 'cantidad': i[2], 'notas': ''})
        w('Recursos', {'id': 'van', 'nombre': 'Van', 'tipo': 'Vehículo', 'capacidad': '', 'notas': ''})
        w('Recursos', {'id': 'newen', 'nombre': 'Bote Newen', 'tipo': 'Bote', 'capacidad': '', 'notas': ''})
        kayak = {'kayak': 1, 'remo': 1, 'chaleco': 1, 'faldon': 1}
        A = [
            ('Arriendo kayak simple', 'Agua', 60, '', '', '', kayak,
             'Kayak, remo, chaleco, faldón y charla de seguridad. También 30 min.', 'Charla de seguridad\nRevisar equipo'),
            ('Arriendo paddle surf', 'Agua', 60, '', '', '', {'paddle': 1, 'remo': 1, 'chaleco': 1, 'traje': 1},
             'Paddle, remo, chaleco, traje de goma y charla de seguridad. También 30 min.', 'Charla de seguridad\nTraje de goma de la talla correcta'),
            ('Trekking Sendero Sur', 'Trekking', 90, 'Baja', '1,5 km', '', {'botas': 1},
             'Guía, charla de seguridad, botas de agua, capa de agua si es necesario y bastones si los requiere.',
             'Botas de agua\nCapas si llueve\nBastones si los piden'),
            ('Trekking Bosque Los Canelos', 'Trekking', 120, 'Baja', '1,8 km', '', {'botas': 1, 'bastones': 1},
             'Guía, charla de seguridad, botas y bastones. Estación de café con galletas en playa Los Choritos. Fotos.',
             'Estación de café en playa Los Choritos\nGalletas\nCámara / fotos'),
            ('Los Canelos + Kayak', 'Agua', 180, 'Baja', '', '', {'kayak': 1, 'remo': 1, 'chaleco': 1, 'faldon': 1, 'botas': 1},
             'Guía, briefing de kayak, charla de seguridad y equipo completo. Aperitivo en playa Los Choritos: frutos secos, '
             'pisco sour, tabla de quesos de La Junta, mesa y mantel.',
             'Kayaks dejados en playa Los Choritos\nFrutos secos\nPisco sour\nTabla de quesos\nMesa y mantel'),
            ('Kayak guiado por el fiordo', 'Agua', 120, 'Media', '', '', kayak,
             'Guía, briefing de kayak, charla de seguridad, equipo completo y fotos de la experiencia.', 'Briefing de kayak\nCámara / fotos'),
            ('Kayak nocturno guiado', 'Agua', 120, 'Media', '', '', {'kayak': 1, 'remo': 1, 'chaleco': 1, 'frontal': 1},
             'Guía, briefing nocturno, charla de seguridad y equipo completo (faldón opcional). Cierre con fogón y bebida caliente.',
             'Frontales cargadas\nFogón preparado\nBebida caliente'),
            ('Kayak Isla Pudú', 'Agua', 180, 'Media', '', '', kayak,
             'Guía, briefing de kayak, charla de seguridad, equipo completo, caminata en la isla, picnic y fotos.', 'Picnic\nCámara / fotos'),
            ('Navegación bote Newen', 'Navegación', 120, 'Baja', '', 'newen', {'chaleco': 1},
             'Guía, briefing de navegación, chalecos salvavidas y una sorpresa regional para degustar. Precio total por bote.',
             'Sorpresa regional\nCombustible del bote\nChalecos'),
            ('Queulat · Laguna Témpanos', 'Queulat', 100, 'Baja', '600 m', 'van', {},
             'Transporte ida y vuelta, guía, entrada al parque, ticket de navegación (opcional, 40 min), termo con café y jarritos.',
             'Entradas al parque\nTickets de navegación\nTermo con café\nJarritos'),
            ('Queulat · Mirador Ventisquero Colgante', 'Queulat', 180, 'Media', '3,3 km', 'van', {},
             'Transporte ida y vuelta, guía, entrada al parque y box lunch.', 'Entradas al parque\nBox lunch (pedir a cocina)'),
            ('Queulat · Laguna Los Pumas', 'Queulat', 360, 'Media alta', '10 km', 'van', {'bastones': 1},
             'Día completo. Transporte ida y vuelta, guía y box lunch.', 'Box lunch (pedir a cocina)\nBotiquín\nRadio / comunicación'),
            ('Visita Pueblo Puyuhuapi', 'Pueblos', 180, 'Baja', '', 'van', {},
             'Transporte ida y vuelta, guía y visita a una cafetería típica del pueblo.', 'Reserva en la cafetería'),
            ('Visita La Junta', 'Pueblos', 180, 'Baja', '', 'van', {},
             'Guía, transporte ida y vuelta, café y pastel, sendero corto con vista al valle.', 'Reserva en la cafetería'),
        ]
        colores = {'Agua': '#2f7fa8', 'Trekking': '#3f8a4f', 'Navegación': '#2b5d8a', 'Queulat': '#6b8f3a', 'Pueblos': '#b0703a'}
        for i, a in enumerate(A):
            w('Actividades', {'id': 'a%d' % (i + 1), 'nombre': a[0], 'categoria': a[1], 'duracion': a[2], 'dificultad': a[3],
                              'longitud': a[4], 'capacidad': '', 'recursoId': a[5], 'descripcion': '', 'incluye': a[7],
                              'implementos': a[6], 'checklist': a[8], 'color': colores.get(a[1], '#1f5f55'), 'activo': 'si'})
        con.commit()
        print('  Datos iniciales creados (14 actividades, 3 guías de ejemplo).')
    finally:
        con.close()


# ───────────────────────── Importar desde la Planilla de Google (.xlsx) ─────────────────────────

def leer_xlsx(ruta):
    """Lee un .xlsx con la biblioteca estándar. Devuelve {nombre_hoja: [[celdas]]}."""
    ns = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
          'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'}
    with zipfile.ZipFile(ruta) as z:
        compartidos = []
        if 'xl/sharedStrings.xml' in z.namelist():
            for si in ET.fromstring(z.read('xl/sharedStrings.xml')).findall('m:si', ns):
                compartidos.append(''.join(t.text or '' for t in si.iter('{%s}t' % ns['m'])))
        rels = {r.get('Id'): r.get('Target') for r in ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))}
        hojas = {}
        for sh in ET.fromstring(z.read('xl/workbook.xml')).find('m:sheets', ns):
            destino = rels[sh.get('{%s}id' % ns['r'])].lstrip('/')
            destino = destino if destino.startswith('xl/') else 'xl/' + destino
            filas = []
            for row in ET.fromstring(z.read(destino)).iter('{%s}row' % ns['m']):
                fila = []
                for c in row.findall('m:c', ns):
                    ref = re.match(r'([A-Z]+)', c.get('r', 'A')).group(1)
                    col = 0
                    for ch in ref:
                        col = col * 26 + ord(ch) - 64
                    while len(fila) < col - 1:
                        fila.append('')
                    t, v = c.get('t'), c.find('m:v', ns)
                    if t == 's' and v is not None:
                        val = compartidos[int(v.text)]
                    elif t == 'inlineStr':
                        val = ''.join(x.text or '' for x in c.iter('{%s}t' % ns['m']))
                    elif v is not None and v.text is not None:
                        val = v.text
                        if t != 'str' and re.fullmatch(r'-?\d+\.0+', val):
                            val = val.split('.')[0]
                    else:
                        val = ''
                    fila.append(val)
                filas.append(fila)
            hojas[sh.get('name')] = filas
    return hojas


def importar_si_hay():
    ruta = os.path.join(BASE, 'importar.xlsx')
    if not os.path.exists(ruta):
        return
    print('  Importando datos desde importar.xlsx …')
    hojas = leer_xlsx(ruta)
    respaldo()
    con = conectar()
    try:
        total = 0
        for tabla in TABLAS:
            if tabla not in hojas or not hojas[tabla]:
                continue
            head = hojas[tabla][0]
            con.execute('DELETE FROM filas WHERE tabla=?', (tabla,))
            for fila in hojas[tabla][1:]:
                if not fila or not str(fila[0]).strip():
                    continue
                obj = {h: (fila[i] if i < len(fila) else '') for i, h in enumerate(head) if h}
                escribir(tabla, obj, con)
                total += 1
            print('    %-12s %d filas' % (tabla, len(hojas[tabla]) - 1))
        con.commit()
    finally:
        con.close()
    nuevo = os.path.join(BASE, 'importado ' + datetime.datetime.now().strftime('%Y-%m-%d %H%M') + '.xlsx')
    os.rename(ruta, nuevo)
    print('  Listo: %d filas importadas. El archivo quedó como "%s".' % (total, os.path.basename(nuevo)))


def respaldo():
    if not os.path.exists(DB):
        return
    destino = os.path.join(DIR_RESPALDOS, 'puyuhuapi ' + datetime.date.today().isoformat() + '.db')
    origen = sqlite3.connect(DB)
    try:
        dst = sqlite3.connect(destino)
        with dst:
            origen.backup(dst)
        dst.close()
    finally:
        origen.close()
    viejos = sorted(glob.glob(os.path.join(DIR_RESPALDOS, 'puyuhuapi *.db')))
    for v in viejos[:-60]:  # guarda los últimos 60 días
        os.remove(v)


# ───────────────────────── Servidor web ─────────────────────────

SHIM = """<script>
/* Versión local: reemplaza google.script.run por llamadas al servidor de esta app. */
window.APP_LOCAL = true;
(function () {
  function corredor() {
    var ok = null, falla = null, p;
    p = new Proxy({}, { get: function (_, fn) {
      if (fn === 'withSuccessHandler') return function (h) { ok = h; return p; };
      if (fn === 'withFailureHandler') return function (h) { falla = h; return p; };
      return function () {
        var args = Array.prototype.slice.call(arguments);
        fetch('/api/' + fn, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(args) })
          .then(function (r) { return r.json(); })
          .then(function (r) { if (r.err) { if (falla) falla(new Error(r.err)); } else if (ok) ok(r.ok); })
          .catch(function () { if (falla) falla(new Error('No se pudo conectar con la app. ¿Está abierta la ventana del servidor en el Mac?')); });
      };
    } });
    return p;
  }
  window.google = { script: { get run() { return corredor(); } } };
})();
</script>
"""


class Manejador(BaseHTTPRequestHandler):
    server_version = 'Puyuhuapi/1.0'

    def log_message(self, *a):
        pass

    def enviar(self, codigo, cuerpo, tipo='text/html; charset=utf-8'):
        datos = cuerpo.encode('utf-8') if isinstance(cuerpo, str) else cuerpo
        self.send_response(codigo)
        self.send_header('Content-Type', tipo)
        self.send_header('Content-Length', str(len(datos)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(datos)

    def do_GET(self):
        ruta = unquote(self.path.split('?')[0])
        if ruta in ('/', '/index.html'):
            with open(INDEX, encoding='utf-8') as f:
                html = f.read()
            self.enviar(200, html.replace('<script>', SHIM + '<script>', 1))
        elif ruta.startswith('/informes/'):
            nombre = os.path.basename(ruta)
            archivo = os.path.join(DIR_INFORMES, nombre)
            if os.path.isfile(archivo):
                with open(archivo, 'rb') as f:
                    self.enviar(200, f.read())
            else:
                self.enviar(404, 'No encontrado')
        else:
            self.enviar(404, 'No encontrado')

    def do_POST(self):
        if not self.path.startswith('/api/'):
            return self.enviar(404, 'No encontrado')
        fn = API.get(self.path[5:])
        try:
            largo = int(self.headers.get('Content-Length') or 0)
            args = json.loads(self.rfile.read(largo) or b'[]')
            if not fn:
                raise ErrorApp('Función desconocida')
            res = {'ok': fn(*args)}
        except ErrorApp as e:
            res = {'err': str(e)}
        except Exception as e:  # noqa: BLE001 — se informa a la app en vez de caerse
            print('  ! Error en %s: %r' % (self.path, e))
            res = {'err': 'Error inesperado: %s' % e}
        self.enviar(200, json.dumps(res, ensure_ascii=False), 'application/json; charset=utf-8')


def ip_local():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('10.255.255.255', 1))  # no envía nada; solo elige la interfaz de red
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def main():
    os.chdir(BASE)
    print('\n  Puyuhuapi Lodge & Spa · Animaciones (versión local)\n')
    preparar_db()
    importar_si_hay()
    sembrar()
    migrar()
    respaldo()
    try:
        servidor = ThreadingHTTPServer(('0.0.0.0', PUERTO), Manejador)
    except OSError:
        print('  La app ya estaba abierta. Abriendo el navegador…')
        webbrowser.open('http://localhost:%d' % PUERTO)
        return
    url = 'http://localhost:%d' % PUERTO
    print('  ✔ App funcionando en este Mac:   %s' % url)
    ip = ip_local()
    if ip and not ip.startswith('127.'):
        print('  ✔ Desde celulares en la misma red WiFi:   http://%s:%d' % (ip, PUERTO))
    print('\n  Datos:      %s' % DB)
    print('  Respaldos:  %s' % DIR_RESPALDOS)
    print('\n  Deja esta ventana abierta mientras usas la app. Para cerrarla: Ctrl + C o cierra la ventana.\n')
    if '--sin-navegador' not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print('\n  App cerrada. ¡Hasta pronto!')


if __name__ == '__main__':
    main()
