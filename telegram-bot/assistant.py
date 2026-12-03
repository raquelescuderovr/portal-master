"""Asistente conversacional inteligente para el Bot de Telegram del Máster.
Soporta multi-turn chat, visión multimodal (fotos de casos y CEPROC) y llamadas a herramientas/acciones para actualizar el portal.
"""
import os
import re
import json
import base64
import urllib.request
import subprocess
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

from config import (
    GEMINI_API_KEY, PORTAL_PUBLIC_URL, INDEX_HTML, BASE_DIR, get_ssl_context
)
import updater
import proposals

HISTORY_FILE = Path(__file__).resolve().parent / "chat_history.json"

DIAS_SEMANA = ['lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo']
MESES = ['', 'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio', 'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre']
MESES_ABR = ['', 'ene', 'feb', 'mar', 'abr', 'may', 'jun', 'jul', 'ago', 'sep', 'oct', 'nov', 'dic']


def get_madrid_now() -> datetime:
    """Obtiene la fecha y hora actual en la zona horaria de España peninsular (Europe/Madrid)."""
    try:
        return datetime.now(ZoneInfo("Europe/Madrid"))
    except Exception:
        return datetime.now()


def format_date_es(d: date, capitalize: bool = False, short_month: bool = False) -> str:
    """Formatea una fecha en español legible con año."""
    dia_nom = DIAS_SEMANA[d.weekday()]
    if capitalize:
        dia_nom = dia_nom.capitalize()
    mes_nom = MESES_ABR[d.month] if short_month else MESES[d.month]
    return f"{dia_nom}, {d.day} de {mes_nom} de {d.year}"


def parse_portal_events(html_path: Path = INDEX_HTML) -> dict:
    """Extrae y parsea dinámicamente el diccionario de eventos (const events = {...}) de index.html."""
    if not html_path.exists():
        return {}
    try:
        with open(html_path, "r", encoding="utf-8") as f:
            content = f.read()

        m = re.search(r'const events\s*=\s*(\{.*?\});\s*(?:const|let|var|function)', content, re.DOTALL)
        if not m:
            return {}

        raw = m.group(1)
        pattern = r"'(\d{4}-\d{2}-\d{2})'\s*:\s*\[(.*?)\](?=\s*,\s*'\d{4}-\d{2}-\d{2}'|\s*\})"
        matches = list(re.finditer(pattern, raw, re.DOTALL))

        events_by_date = {}
        for match in matches:
            date_str = match.group(1)
            items_block = match.group(2)
            item_blocks = re.findall(r'\{(.*?)\}', items_block, re.DOTALL)
            day_events = []
            for ib in item_blocks:
                ev = {}
                field_matches = re.finditer(r'([a-zA-Z0-9_]+)\s*:\s*(?:\'([^\']*)\'|\"([^\"]*)\"|([^\',}\s]+))', ib)
                for fm in field_matches:
                    k = fm.group(1)
                    v = fm.group(2) if fm.group(2) is not None else (fm.group(3) if fm.group(3) is not None else fm.group(4))
                    if v == 'true':
                        v = True
                    elif v == 'false':
                        v = False
                    ev[k] = v
                if ev:
                    day_events.append(ev)
            events_by_date[date_str] = day_events
        return events_by_date
    except Exception as e:
        print(f"[Assistant] Error al parsear eventos de {html_path}: {e}")
        return {}


def parse_portal_deliveries(html_path: Path = INDEX_HTML) -> list:
    """Extrae y parsea la lista oficial de entregas (const deliveries = [...]) de index.html."""
    if not html_path.exists():
        return []
    try:
        with open(html_path, "r", encoding="utf-8") as f:
            content = f.read()

        m = re.search(r'const deliveries\s*=\s*\[(.*?)\];', content, re.DOTALL)
        if not m:
            return []

        raw = m.group(1)
        items = re.findall(r'\{(.*?)\}', raw, re.DOTALL)
        deliveries = []
        for it in items:
            ev = {}
            for k in ['title', 'teacher', 'subject', 'status', 'detailKey', 'subjectName']:
                match = re.search(rf"{k}\s*:\s*['\"](.*?)['\"]", it)
                if match:
                    ev[k] = match.group(1)
            sub_m = re.search(r'submitted\s*:\s*(true|false)', it)
            if sub_m:
                ev['submitted'] = (sub_m.group(1) == 'true')
            if ev:
                deliveries.append(ev)
        return deliveries
    except Exception as e:
        print(f"[Assistant] Error al parsear entregas de {html_path}: {e}")
        return []


def get_today_schedule_summary() -> str:
    """Devuelve el horario de clases de hoy con precisión; si no hay docencia hoy, muestra las próximas clases."""
    now = get_madrid_now()
    today = now.date()
    events = parse_portal_events()
    today_evs = events.get(today.isoformat(), [])

    if today_evs:
        lines = [f"🗓️ <b>Docencia de hoy ({format_date_es(today, capitalize=True)}):</b>"]
        for s in today_evs:
            hora = f"{s.get('start', '')} – {s.get('end', '')}".strip(' –')
            nom = s.get('name', '')
            doc = s.get('teacher', '')
            lug = s.get('place', 'Colegio de Abogados')
            doc_str = f" | Docente: <b>{doc}</b>" if doc else ""
            lines.append(f"• <b>{hora}:</b> {nom}{doc_str}\n  📍 <i>{lug}</i>")
        return "\n".join(lines)
    else:
        # Buscar el próximo día con clases lectivas
        next_day = None
        next_evs = []
        for i in range(1, 14):
            cand = today + timedelta(days=i)
            evs = events.get(cand.isoformat(), [])
            academic_evs = [e for e in evs if not e.get('isPersonal', False)]
            if academic_evs:
                next_day = cand
                next_evs = academic_evs
                break
            elif evs and not next_evs:
                next_day = cand
                next_evs = evs
                break

        res = [f"🗓️ <b>Hoy ({format_date_es(today, capitalize=True)}):</b>\nNo hay clases programadas hoy (fin de semana o jornada sin docencia)."]
        if next_day and next_evs:
            es_manana = (next_day == today + timedelta(days=1))
            kicker = f"➡️ <b>Próximas clases (mañana, {format_date_es(next_day)}):</b>" if es_manana else f"➡️ <b>Próximas clases ({format_date_es(next_day, capitalize=True)}):</b>"
            res.append(f"\n{kicker}")
            for s in next_evs:
                hora = f"{s.get('start', '')} – {s.get('end', '')}".strip(' –')
                nom = s.get('name', '')
                doc = s.get('teacher', '')
                lug = s.get('place', 'Colegio de Abogados')
                doc_str = f" | Docente: <b>{doc}</b>" if doc else ""
                res.append(f"• <b>{hora}:</b> {nom}{doc_str}\n  📍 <i>{lug}</i>")
        return "\n".join(res)


def get_tomorrow_schedule_summary() -> str:
    """Devuelve exactamente el horario de clases de mañana."""
    now = get_madrid_now()
    tomorrow = now.date() + timedelta(days=1)
    events = parse_portal_events()
    tomorrow_evs = events.get(tomorrow.isoformat(), [])

    if tomorrow_evs:
        lines = [f"🗓️ <b>Docencia de mañana ({format_date_es(tomorrow, capitalize=True)}):</b>"]
        for s in tomorrow_evs:
            hora = f"{s.get('start', '')} – {s.get('end', '')}".strip(' –')
            nom = s.get('name', '')
            doc = s.get('teacher', '')
            lug = s.get('place', 'Colegio de Abogados')
            doc_str = f" | Docente: <b>{doc}</b>" if doc else ""
            lines.append(f"• <b>{hora}:</b> {nom}{doc_str}\n  📍 <i>{lug}</i>")
        return "\n".join(lines)
    else:
        return f"🗓️ <b>Mañana ({format_date_es(tomorrow, capitalize=True)}):</b>\nNo hay clases programadas para mañana."


def get_upcoming_schedule_summary(days: int = 7) -> str:
    """Devuelve el resumen de clases y eventos de los próximos días."""
    now = get_madrid_now()
    today = now.date()
    events = parse_portal_events()

    out = [f"📅 <b>Agenda de los próximos {days} días (desde {format_date_es(today, capitalize=True, short_month=True)}):</b>"]
    found_any = False
    for i in range(days):
        d = today + timedelta(days=i)
        evs = events.get(d.isoformat(), [])
        if not evs:
            continue
        found_any = True
        prefix = " (Hoy)" if i == 0 else (" (Mañana)" if i == 1 else "")
        out.append(f"\n<b>🗓️ {format_date_es(d, capitalize=True, short_month=True)}{prefix}:</b>")
        for s in evs:
            hora = f"{s.get('start', '')} – {s.get('end', '')}".strip(' –')
            nom = s.get('name', '')
            doc = s.get('teacher', '')
            doc_str = f" (Prof: {doc})" if doc else ""
            out.append(f"• <b>{hora}:</b> {nom}{doc_str}")
    if not found_any:
        out.append("<i>No hay eventos registrados en este período.</i>")
    return "\n".join(out)


def get_deliveries_summary() -> str:
    """Devuelve el balance y estado real de las entregas del portal."""
    delivs = parse_portal_deliveries()
    pendientes = [d for d in delivs if not d.get("submitted", False)]
    entregadas = [d for d in delivs if d.get("submitted", False)]

    lines = ["✍️ <b>Estado de entregas del Máster:</b>"]
    lines.append(f"• <b>Total registradas:</b> {len(delivs)} ({len(pendientes)} pendientes, {len(entregadas)} completadas)")

    if pendientes:
        lines.append("\n⏳ <b>Prácticas pendientes:</b>")
        for p in pendientes:
            lines.append(f"• <b>{p.get('title')}</b>\n  Docente: <b>{p.get('teacher')}</b> | {p.get('status')}")
    else:
        lines.append("\n🎉 <i>¡No hay prácticas pendientes ahora mismo! Todas al día.</i>")

    if entregadas:
        lines.append("\n✅ <b>Entregadas con éxito recientemente:</b>")
        for e in entregadas:
            lines.append(f"• {e.get('title')} ({e.get('teacher', '')})")

    return "\n".join(lines)


def parse_portal_teachers(html_path: Path = INDEX_HTML) -> list:
    """Extrae y parsea el directorio completo del profesorado (const teacherDirectory = [...]) de index.html."""
    if not html_path.exists():
        return []
    try:
        with open(html_path, "r", encoding="utf-8") as f:
            content = f.read()

        m = re.search(r'const teacherDirectory\s*=\s*\[(.*?)\];\s*(?:const|let|var|function)', content, re.DOTALL)
        if not m:
            return []

        raw = m.group(1)
        blocks = re.split(r'\n\s*\},\s*\n\s*\{', raw)
        teachers = []
        for b in blocks:
            n = re.search(r"name:'([^']*)'", b)
            br = re.search(r"branch:'([^']*)'", b)
            ro = re.search(r"role:'([^']*)'", b)
            gb = re.search(r"gradeBadge:'([^']*)'", b)
            su = re.search(r"summary:'([^']*)'", b)
            gd = re.search(r"grade:\{.*?detail:'([^']*)'", b, re.DOTALL)
            sessions = re.findall(r"\{date:'([^']*)',dayLabel:'([^']*)',time:'([^']*)'[^}]*topic:'([^']*)'", b)
            practices = re.findall(r"\{title:'([^']*)',status:'([^']*)'", b)
            mails = re.findall(r"\{title:'([^']*)',key:'([^']*)'\}", b)

            if n:
                teachers.append({
                    "name": n.group(1),
                    "branch": br.group(1) if br else "",
                    "role": ro.group(1) if ro else "",
                    "gradeBadge": gb.group(1) if gb else "",
                    "summary": su.group(1) if su else "",
                    "gradeDetail": gd.group(1) if gd else "",
                    "sessions": [{"date": s[0], "dayLabel": s[1], "time": s[2], "topic": s[3]} for s in sessions],
                    "practices": [{"title": p[0], "status": p[1]} for p in practices],
                    "mails": [{"title": ml[0], "key": ml[1]} for ml in mails]
                })
        return teachers
    except Exception as e:
        print(f"[Assistant] Error al parsear profesores de {html_path}: {e}")
        return []


def parse_portal_messages(html_path: Path = INDEX_HTML, limit: int = 12) -> list:
    """Extrae los últimos avisos y correos registrados en el portal (const messages y const mailSummaries)."""
    if not html_path.exists():
        return []
    try:
        with open(html_path, "r", encoding="utf-8") as f:
            content = f.read()

        ms = re.search(r'const mailSummaries\s*=\s*\{(.*?)\};', content, re.DOTALL)
        summaries = {}
        if ms:
            for sm in re.finditer(r"([a-zA-Z0-9_]+)\s*:\s*'((?:\\'|[^'])*)'", ms.group(1)):
                summaries[sm.group(1)] = sm.group(2).replace("\\'", "'")

        m = re.search(r'const messages\s*=\s*\[(.*?)\];', content, re.DOTALL)
        if not m:
            return []

        items = re.findall(r'\{(.*?)\}', m.group(1), re.DOTALL)
        msgs = []
        for it in items[:limit]:
            dt = re.search(r"date:'([^']*)'", it)
            ti = re.search(r"title:'([^']*)'", it)
            te = re.search(r"teacher:'([^']*)'", it)
            ky = re.search(r"key:'([^']*)'", it)
            k_val = ky.group(1) if ky else ""
            if ti:
                msgs.append({
                    "date": dt.group(1) if dt else "",
                    "title": ti.group(1),
                    "teacher": te.group(1) if te else "",
                    "summary": summaries.get(k_val, "")
                })
        return msgs
    except Exception as e:
        print(f"[Assistant] Error al parsear correos de {html_path}: {e}")
        return []


def get_portal_summary() -> str:
    """Extrae un resumen factual completo del portal desde index.html (agenda, entregas, profesorado y correos)."""
    try:
        events = parse_portal_events()
        deliveries = parse_portal_deliveries()
        teachers = parse_portal_teachers()
        messages = parse_portal_messages(limit=12)
        now = get_madrid_now()
        today = now.date()
        tomorrow = today + timedelta(days=1)

        summary_lines = []
        summary_lines.append(f"Fecha actual del sistema: {format_date_es(today, capitalize=True)} (Europe/Madrid).")
        summary_lines.append(f"Mañana: {format_date_es(tomorrow, capitalize=True)}.")

        # Próximas clases de los próximos 14 días
        summary_lines.append("\nAGENDA OFICIAL DE CLASES Y DOCENTES (PRÓXIMOS 14 DÍAS):")
        for i in range(14):
            d = today + timedelta(days=i)
            evs = events.get(d.isoformat(), [])
            if evs:
                prefix = " [HOY]" if i == 0 else (" [MAÑANA]" if i == 1 else "")
                summary_lines.append(f"  • {format_date_es(d, short_month=True)}{prefix}:")
                for e in evs:
                    h = f"{e.get('start', '')}–{e.get('end', '')}".strip('–')
                    t = e.get('teacher', '')
                    n = e.get('name', '')
                    lug = e.get('place', '')
                    summary_lines.append(f"     - [{h}] {n} | Docente: {t or 'N/A'} | Lugar: {lug}")

        # Entregas
        pendientes = [d for d in deliveries if not d.get("submitted", False)]
        summary_lines.append("\nENTREGAS Y PLAZOS EN EL PORTAL:")
        if pendientes:
            for p in pendientes:
                summary_lines.append(f"  • ⏳ PENDIENTE: {p.get('title')} | Docente: {p.get('teacher')} | Materia: {p.get('subject', '')} | Plazo: {p.get('status')}")
        else:
            summary_lines.append("  • Ninguna entrega pendiente.")

        entregadas = [d for d in deliveries if d.get("submitted", False)]
        if entregadas:
            summary_lines.append("  • COMPLETADAS:")
            for e in entregadas:
                summary_lines.append(f"     - ✓ {e.get('title')} ({e.get('teacher', '')})")

        # Últimos avisos y correos oficiales
        if messages:
            summary_lines.append("\nÚLTIMOS CORREOS Y AVISOS OFICIALES RECIBIDOS:")
            for msg in messages:
                summary_lines.append(f"  • [{msg['date']}] {msg['title']} (Docente/Remitente: {msg['teacher']}): {msg['summary']}")

        # Directorio completo de profesores (fichas, resúmenes, sesiones, notas y prácticas)
        if teachers:
            summary_lines.append("\nDIRECTORIO COMPLETO DEL PROFESORADO DEL MÁSTER (FICHAS, MATERIAS, SESIONES, NOTAS Y PRÁCTICAS):")
            for t in teachers:
                t_line = f"  • {t['name']} [{t['branch']}] — {t['role']} | Estado/Calificación: {t['gradeBadge']}"
                if t['summary']:
                    t_line += f"\n     - Resumen docente: {t['summary']}"
                if t['gradeDetail']:
                    t_line += f"\n     - Detalle de evaluación/estado: {t['gradeDetail']}"
                if t['sessions']:
                    s_list = "; ".join([f"{s['dayLabel']} ({s['time']}): {s['topic']}" for s in t['sessions']])
                    t_line += f"\n     - Sesiones impartidas/programadas: {s_list}"
                if t['practices']:
                    p_list = "; ".join([f"{p['title']} [{p['status']}]" for p in t['practices']])
                    t_line += f"\n     - Prácticas/evaluaciones asociadas: {p_list}"
                if t['mails']:
                    m_list = "; ".join([ml['title'] for ml in t['mails']])
                    t_line += f"\n     - Comunicaciones/correos asociados: {m_list}"
                summary_lines.append(t_line)

        return "\n".join(summary_lines)
    except Exception as e:
        return f"Información del portal disponible: {e}"


def build_system_instruction() -> str:
    now = get_madrid_now()
    today = now.date()
    tomorrow = today + timedelta(days=1)
    today_str = format_date_es(today, capitalize=True)
    tomorrow_str = format_date_es(tomorrow, capitalize=True)
    now_hour_str = now.strftime("%H:%M")

    portal_info = get_portal_summary()

    return f"""Eres el Asistente Académico Personal de Raquel Escudero Valcárcel-Ríos para el Máster Universitario en Abogacía y Procura (MUAP) en A Coruña (UDC, Ilustre Colegio Provincial de Abogados de A Coruña - ICACOR, y Colegio de Procuradores).

TEMPORALIDAD Y EXACTITUD CRÍTICA:
• Hoy es: {today_str}, son las {now_hour_str} h en España peninsular (Europe/Madrid).
• Mañana es: {tomorrow_str}.

ESTADO, AGENDA, ENTREGAS, CORREOS Y PROFESORADO OFICIAL DEL PORTAL DE RAQUEL:
{portal_info}

REGLAS DE MÁXIMA FIDELIDAD TEMPORAL, HORARIA Y DOCENTE (SUPER EXACTO):
• Tu ÚNICA fuente de verdad para horarios, clases, fichas de docentes, sesiones, calificaciones, avisos y plazos de entrega es la información oficial de arriba, extraída directamente del portal de Raquel.
• Cuando Raquel te pida un resumen sobre un profesor o profesora en concreto, utiliza todos los datos de su ficha en el DIRECTORIO COMPLETO DEL PROFESORADO (rama Abogacía/Procura, materia/rol, resumen de lo que imparte, fechas y horas exactas de sus sesiones pasadas o futuras, prácticas o casos prácticos asociados, correos/materiales enviados y nota o estado de evaluación).
• Cuando Raquel te pregunte qué clases tiene hoy ({today_str}), qué clases tiene mañana ({tomorrow_str}) o en cualquier día, responde con MÁXIMA EXACTITUD horaria y de profesores según la AGENDA OFICIAL.
• Si hoy no hay clases (p. ej. es fin de semana o día sin docencia), indícalo claramente y dile de inmediato qué clases tiene el próximo día lectivo.
• NUNCA inventes horarios ni menciones docentes de fechas pasadas como si fueran futuros.
• Sé riguroso, resolutivo, claro y conciso.

Tu personalidad y estilo de conversación:
• Mantén una conversación completamente fluida, inteligente, cercana, resolutiva y jurídicamente precisa (al estilo ChatGPT / Gemini avanzado).
• No eres un simple robot de comandos rígidos: dialogas, explicas casos prácticos, analizas enunciados o leyes (LAJG, LEC, LECrim, etc.), propones esquemas procesales y aceptas instrucciones y matices que te dé Raquel.
• Raquel te enviará con frecuencia fotos o capturas de pantalla de casos prácticos (de CEPROC o repartidos en clase), pantallazos de correos o avisos institucionales, y te dará explicaciones complementarias.
• Escucha atentamente sus indicaciones y responde a sus dudas con rigor jurídico y claridad práctica.

DIRECTIVAS DE ACCIÓN AUTOMÁTICA EN EL PORTAL ACADÉMICO:
Cuando corresponda guardar información en el portal tras una petición o envío de Raquel, incluye al final de tu respuesta EXACTAMENTE una de las siguientes directivas JSON:

1) Para calificaciones oficiales o notas de tests/evaluaciones:
  [ACCION:GUARDAR_NOTA:{{"titulo": "Título de la prueba o evaluación", "docente": "Nombre del profesor/a", "materia": "Nombre de la asignatura", "nota": "10 / 10", "tipo_nota": "Nota oficial", "remitente": "accesoabogaciaprocura@... o ICA Coruña", "resumen": "Resumen ejecutivo", "cuerpo": "Detalle del correo o acta", "desglose": [{{"label": "Test", "val": "4 / 4"}}, {{"label": "Escritos", "val": "6 / 6"}}]}}]

2) Para nuevas prácticas, casos prácticos o tareas:
  [ACCION:GUARDAR_PRACTICA:{{"titulo": "...", "docente": "...", "materia": "...", "plazo": "...", "detalles": "..."}}]

3) Para correos informativos o avisos generales:
  [ACCION:GUARDAR_CORREO:{{"titulo": "...", "remitente": "...", "docente": "...", "materia": "...", "resumen": "...", "cuerpo": "..."}}]

4) Cuando Raquel indique que ya ha entregado o completado una práctica pendiente:
  [ACCION:COMPLETAR_PRACTICA:{{"termino": "título o docente de la práctica"}}]

Contexto docente y académico:
• Turno de tarde (Grupo 2).
• Sede habitual: Colegio Provincial de Abogados de A Coruña (ICACOR).

REGLA FUNDAMENTAL CEPROC vs ICACOR (ABOGACÍA vs PROCURA):
• La plataforma CEPROC / CPROC es ÚNICA Y EXCLUSIVAMENTE para la rama de Procura (procuradores).
• Los abogados (como José Luis Delgado Domínguez o materias de Abogacía) NUNCA dan ni gestionan prácticas por el CEPROC; no tiene nada que ver con ellos.
• Las prácticas de José Luis Delgado se entregan exclusivamente:
  - Por correo electrónico a: secretariatecnico@icacor.org
  - O en mano en formato físico en la sede del Colegio de Abogados de A Coruña (ICACOR).
• NUNCA derives a CEPROC ni sugieras la plataforma CPROC para prácticas o materias de Abogacía.
• Vincula siempre las consultas de Delgado a su correo del módulo ('schedule') o a la foto/enunciado facilitado en clase.
• Web pública del portal: {PORTAL_PUBLIC_URL}
"""

def load_histories() -> dict:
    """Carga los historiales de conversación persistidos."""
    if HISTORY_FILE.exists():
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_histories(histories: dict):
    """Guarda los historiales de conversación."""
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(histories, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[Assistant] Error al guardar historial: {e}")

def reset_chat_history(chat_id: int):
    """Limpia el historial de la conversación para ese chat."""
    h = load_histories()
    cid_str = str(chat_id)
    if cid_str in h:
        del h[cid_str]
        save_histories(h)

def _extract_balanced_action(resp_text: str):
    """Extrae de forma robusta una directiva [ACCION:TIPO:{...}] soportando objetos/arrays anidados
    y reparando saltos de línea literales o comas sobrantes dentro del JSON."""
    start_m = re.search(
        r'\[ACCION:(GUARDAR_NOTA|GUARDAR_PRACTICA|GUARDAR_CORREO|COMPLETAR_PRACTICA):\s*\{',
        resp_text
    )
    if not start_m:
        return None

    act_type = start_m.group(1)
    json_start = start_m.end() - 1  # posición de '{'
    depth = 0
    in_str = False
    escape = False
    json_end = -1

    for idx in range(json_start, len(resp_text)):
        ch = resp_text[idx]
        if in_str:
            if escape:
                escape = False
            elif ch == '\\':
                escape = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    json_end = idx + 1
                    break

    if json_end == -1:
        return (act_type, None, start_m.start(), len(resp_text), "JSON de acción incompleto (llaves sin cerrar).")

    # Buscar el cierre ']' inmediatamente después del objeto JSON
    tail_idx = json_end
    while tail_idx < len(resp_text) and resp_text[tail_idx] in ' \t\r\n':
        tail_idx += 1
    block_end = tail_idx + 1 if (tail_idx < len(resp_text) and resp_text[tail_idx] == ']') else json_end

    raw_json = resp_text[json_start:json_end]
    candidates = [raw_json]
    # Reparación 1: escapar saltos de línea literales dentro de cadenas y eliminar comas finales
    repaired = re.sub(r',\s*([}\]])', r'\1', raw_json)
    repaired = repaired.replace('\r\n', '\\n').replace('\n', '\\n')
    candidates.append(repaired)

    last_err = ""
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return (act_type, parsed, start_m.start(), block_end, None)
        except Exception as e:
            last_err = str(e)

    return (act_type, None, start_m.start(), block_end, last_err)


def execute_action(action_type: str, args: dict) -> str:
    """Ejecuta una acción detectada en el mensaje de la IA y actualiza el portal."""
    try:
        # Sincronizar antes de leer para evitar sobrescribir cambios más recientes en main
        updater.sync_latest_repo()

        with open(INDEX_HTML, "r", encoding="utf-8") as f:
            current_content = f.read()

        if action_type == "GUARDAR_NOTA":
            titulo = args.get("titulo", "Calificación oficial")
            docente = args.get("docente", "Docente del Máster")
            materia = args.get("materia", "Práctica Procesal Civil")
            nota = args.get("nota", "10 / 10")
            tipo_nota = args.get("tipo_nota", "Nota oficial")
            remitente = args.get("remitente", "accesoabogaciaprocura@procuradores-coruna.com")
            resumen = args.get("resumen", titulo)
            cuerpo = args.get("cuerpo", "")
            desglose = args.get("desglose", [])
            now_dt = get_madrid_now()
            now_str = f"{now_dt.day} {MESES_ABR[now_dt.month]} {now_dt.year} ({now_dt.strftime('%H:%M')})"
            timestamp_suffix = str(int(now_dt.timestamp()))[-6:]
            mail_key = "mail_nota_" + timestamp_suffix
            grade_id = "grade_" + timestamp_suffix
            mat_l = materia.lower()
            if "procesal civil" in mat_l or "ejecución" in mat_l or "económica" in mat_l:
                sub_ref = "Procura|Actuación procesal|6"
            elif "laboral" in mat_l:
                sub_ref = "Abogacía|Derecho laboral|0"
            elif "deontolog" in mat_l:
                sub_ref = "Procura|Deontología y responsabilidad|0"
            else:
                sub_ref = "Procura|Técnicas instrumentales|2"

            # 1. Registrar el correo en el portal
            new_html = updater.add_mail_entry(
                current_content, now_str, titulo, remitente, mail_key,
                docente, sub_ref, resumen, cuerpo, remitente
            )

            # 2. Registrar la nota en Notas & Tests, Ficha del Profesor y Asignatura
            kicker_txt = f"Evaluación oficial por correo · {now_str}"
            desc_txt = f"Calificación comunicada oficialmente por {remitente}: {titulo}. Nota: {nota}."
            new_html = updater.add_grade_entry(
                new_html, grade_id, titulo, kicker_txt, nota, tipo_nota,
                docente, sub_ref, mail_key, desc_txt, desglose,
                subject_name=materia
            )

            commit_msg = f"Registrar calificación: {titulo} ({docente}: {nota}) [vía Telegram]"
            ok_save = updater.save_and_commit(new_html, commit_msg)
            if not ok_save:
                return "\n\n⚠️ <b>No se pudo publicar la calificación en el portal</b> (falló la validación o la subida a GitHub). Revisa los logs del bot."
            return (
                f"\n\n⭐ <b>¡Calificación registrada con éxito en ambos portales!</b>\n"
                f"• <b>Tu portal personal:</b> Registrada tu nota de {nota} ({tipo_nota}) en expediente, ficha de {docente} y buzón.\n"
                f"• <b>Portal del Estudiante:</b> Sincronizado automáticamente (habilitada la ficha y casilla interactiva en su Cuaderno de Notas para que registren su propia nota privadamente).\n"
                f"• <b>Profesor/a:</b> {docente}\n"
                f"• <b>Asignatura:</b> {materia}\n"
                f"• <b>Correo clasificado:</b> {titulo} (privado en tu buzón)\n"
                f"🌐 <a href='{PORTAL_PUBLIC_URL}'>Ver en tu portal web</a>"
            )

        elif action_type == "GUARDAR_PRACTICA":
            titulo = args.get("titulo", "Caso práctico")
            docente = args.get("docente", "Docente asignado")
            materia = args.get("materia", "Actuación procesal")
            plazo = args.get("plazo", "Por determinar")
            detalles = args.get("detalles", "")
            now_dt = get_madrid_now()
            now_str = f"{now_dt.day} {MESES_ABR[now_dt.month]} {now_dt.year}"

            new_html = updater.add_ceproc_task(
                current_content, now_str, titulo, docente, materia,
                "Abogacía|Técnicas instrumentales|3", f"⏳ Pendiente (Plazo: {plazo} · Asignada: {now_str})", plazo, detalles
            )
            commit_msg = f"Añadir práctica: {titulo} ({docente}) [vía Telegram]"
            ok_save = updater.save_and_commit(new_html, commit_msg)
            if not ok_save:
                return "\n\n⚠️ <b>No se pudo guardar la práctica en el portal</b> (falló la validación o la subida a GitHub)."
            return (
                f"\n\n📌 <b>Práctica registrada en el portal:</b> «{titulo}»\n"
                f"• <b>Docente:</b> {docente} (vinculada en su ficha de profesor)\n"
                f"• <b>Asignatura:</b> {materia}\n"
                f"• <b>Plazo de vencimiento:</b> {plazo}\n"
                f"• <b>Fecha de asignación:</b> {now_str}\n"
                f"• <b>Ubicación:</b> Pestaña de Entregas y panel docente\n"
                f"🌐 <a href='{PORTAL_PUBLIC_URL}'>Ver en tu portal web</a>"
            )

        elif action_type == "GUARDAR_CORREO":
            titulo = args.get("titulo", "Aviso académico")
            remitente = args.get("remitente", "master.abogacia@icacor.org")
            docente = args.get("docente", "Administración del Máster")
            materia = args.get("materia", "Técnicas instrumentales")
            resumen = args.get("resumen", titulo)
            cuerpo = args.get("cuerpo", "")
            now_dt = get_madrid_now()
            now_str = f"{now_dt.day} {MESES_ABR[now_dt.month]} {now_dt.year} ({now_dt.strftime('%H:%M')})"
            key_name = "mail_" + str(int(now_dt.timestamp()))[-6:]

            new_html = updater.add_mail_entry(
                current_content, now_str, titulo, remitente, key_name,
                docente, "Abogacía|Técnicas instrumentales|3", resumen, cuerpo, remitente
            )
            commit_msg = f"Incorporar aviso: {titulo} [vía Telegram]"
            ok_save = updater.save_and_commit(new_html, commit_msg)
            if not ok_save:
                return "\n\n⚠️ <b>No se pudo publicar el aviso en el portal</b> (falló la validación o la subida a GitHub)."
            return f"\n\n📌 <b>Aviso incorporado al portal:</b> «{titulo}» (vinculado con {docente})\n🌐 <a href='{PORTAL_PUBLIC_URL}'>Ver en tu portal web</a>"

        elif action_type == "COMPLETAR_PRACTICA":
            termino = args.get("termino", "")
            new_html, found = updater.mark_delivery_completed(current_content, termino)
            if found:
                commit_msg = f"Marcar entrega completada: {termino} [vía Telegram]"
                ok_save = updater.save_and_commit(new_html, commit_msg)
                if not ok_save:
                    return "\n\n⚠️ <b>Se localizó la práctica pero no se pudo subir el cambio a GitHub.</b>"
                return f"\n\n✅ <b>Práctica marcada como entregada en tu portal web:</b> «{termino}»\n🌐 <a href='{PORTAL_PUBLIC_URL}'>Ver portal</a>"
            else:
                return f"\n\n⚠️ <i>No se encontró ninguna entrega pendiente que coincida con «{termino}».</i>"

    except Exception as e:
        print(f"[Assistant] Error al ejecutar acción {action_type}: {e}", flush=True)
        return f"\n\n⚠️ <i>Nota: Hubo un inconveniente al actualizar el archivo local: {e}</i>"

    return ""

def execute_tool(func_name: str, args: dict) -> dict:
    """Función de conveniencia para comandos de consulta directa."""
    if func_name == "consultar_hoy":
        return {
            "texto": get_today_schedule_summary()
        }
    elif func_name in ("consultar_manana", "consultar_mañana"):
        return {
            "texto": get_tomorrow_schedule_summary()
        }
    elif func_name == "consultar_semana":
        return {
            "texto": get_upcoming_schedule_summary(days=7)
        }
    elif func_name == "consultar_entregas":
        return {
            "texto": get_deliveries_summary()
        }
    return {}

def chat(chat_id: int, user_text: str = "", media_bytes: bytes = None, mime_type: str = "image/jpeg", image_bytes: bytes = None, user_id: int = None) -> str:
    """Envía un mensaje al LLM manteniendo el hilo conversacional y generando propuestas de cambio protegidas."""
    if not GEMINI_API_KEY:
        return (
            "⚠️ <b>Falta configurar la clave de IA (GEMINI_API_KEY)</b> en el archivo <code>.env</code>.\n\n"
            "Puedes obtener tu clave gratuita en: <a href='https://aistudio.google.com/app/apikey'>Google AI Studio</a>."
        )

    if user_id is None:
        user_id = chat_id

    if image_bytes and not media_bytes:
        media_bytes = image_bytes

    histories = load_histories()
    cid_str = str(chat_id)
    chat_history = histories.get(cid_str, [])

    # Construir el nuevo turno de usuario
    user_parts = []
    if media_bytes:
        if mime_type.startswith("image/") and len(media_bytes) > 500 * 1024:
            tmp_in = "/tmp/asst_in.jpg"
            tmp_out = "/tmp/asst_opt.jpg"
            try:
                with open(tmp_in, "wb") as f:
                    f.write(media_bytes)
                subprocess.run(["sips", "-Z", "1200", tmp_in, "--out", tmp_out], capture_output=True)
                if os.path.exists(tmp_out):
                    with open(tmp_out, "rb") as f:
                        media_bytes = f.read()
            except Exception:
                pass

        b64_data = base64.b64encode(media_bytes).decode("utf-8")
        user_parts.append({
            "inline_data": {
                "mime_type": mime_type,
                "data": b64_data
            }
        })

    if user_text:
        user_parts.append({"text": user_text})
    elif media_bytes and not user_text:
        if mime_type.startswith("audio/"):
            user_parts.append({"text": "Mensaje de voz de Raquel. Escucha el audio atentamente, responde con naturalidad y atiende a sus dudas o indicaciones para el Máster."})
        else:
            user_parts.append({"text": "Te comparto esta foto de un documento o caso práctico del Máster. Analízala y cuéntame qué contiene."})

    chat_history.append({"role": "user", "parts": user_parts})

    if len(chat_history) > 10:
        chat_history = chat_history[-10:]

    system_inst = build_system_instruction()

    models_to_try = [
        ("gemini-2.5-flash", {}),
        ("gemini-3.5-flash", {}),
        ("gemini-3.6-flash", {}),
        ("gemini-3.8-flash", {}),
        ("gemini-flash-lite-latest", {})
    ]

    resp_text = ""
    last_err = None
    ssl_ctx = get_ssl_context()
    for m_name, extra_gen_cfg in models_to_try:
        clean_key = GEMINI_API_KEY.strip()
        # Seguridad: la clave API NUNCA se pasa en la URL para evitar registros en servidores intermedios
        api_url = f"https://generativelanguage.googleapis.com/v1beta/models/{m_name}:generateContent"
        
        gen_cfg = {"temperature": 0.2}
        gen_cfg.update(extra_gen_cfg)

        payload = {
            "system_instruction": {"parts": [{"text": system_inst}]},
            "contents": chat_history,
            "generationConfig": gen_cfg
        }

        req_data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Master-AI-Assistant/2.0",
            "x-goog-api-key": clean_key
        }
        req = urllib.request.Request(
            api_url,
            data=req_data,
            headers=headers,
            method="POST"
        )

        try:
            with urllib.request.urlopen(req, timeout=35, context=ssl_ctx) as resp:
                resp_json = json.loads(resp.read().decode())
                candidate = resp_json.get("candidates", [{}])[0]
                parts = candidate.get("content", {}).get("parts", [])
                text_parts = [p["text"] for p in parts if "text" in p]
                resp_text = "\n".join(text_parts).strip()
                if resp_text:
                    break
        except Exception as err:
            last_err = err
            # Loguear sin imprimir la clave
            err_code = getattr(err, "code", "")
            print(f"[Assistant] Error con {m_name}: {err.__class__.__name__} {err_code}. Probando siguiente modelo...", flush=True)

    if not resp_text:
        return "⚠️ Ocurrió un error al procesar tu mensaje con el servicio de IA. Inténtalo de nuevo en unos instantes."

    # Seguridad: las acciones generadas por la IA NO son autorizaciones directas.
    # Se genera una propuesta pendiente en dos fases que requiere confirmación explícita fuera de la IA.
    proposal_note = ""
    extracted = _extract_balanced_action(resp_text)
    if extracted:
        act_type, act_args, start_pos, end_pos, parse_err = extracted
        if act_args is not None:
            ok_prop, msg_prop, prop = proposals.create_proposal(
                action_type=act_type,
                raw_payload=act_args,
                user_id=str(user_id),
                chat_id=str(chat_id)
            )
            if ok_prop and prop:
                proposal_note = "\n\n" + proposals.format_proposal_preview(prop)
            else:
                proposal_note = f"\n\n⚠️ <i>No se pudo generar la propuesta de cambio: {msg_prop}</i>"
        else:
            print(f"[Assistant] Error al parsear JSON de acción {act_type}: {parse_err}", flush=True)
            proposal_note = (
                f"\n\n⚠️ <i>Detecté la acción <code>{act_type}</code> pero falló el formato de la propuesta. "
                f"Pídeme «genera la propuesta para guardarlo» para intentarlo de nuevo.</i>"
            )
        resp_text = (resp_text[:start_pos] + resp_text[end_pos:]).strip()

    final_reply = resp_text + proposal_note

    chat_history.append({"role": "model", "parts": [{"text": resp_text}]})
    histories[cid_str] = chat_history
    save_histories(histories)

    return final_reply
