"""
Sleep Tracker — Flask application entry point.
All REST API routes for CRUD operations, statistics, and reports.
"""

import os
import sys
import json
import base64
import threading
import urllib.parse
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from flask import Flask, request, jsonify, render_template, redirect
from werkzeug.exceptions import HTTPException
from database import init_db, get_connection
from reports import generate_report, get_quick_stats
import models as models
from models import meal as meal_models
from models import nutrition as nutrition
from models import period as period_models
from models import daily_report as daily_report_models
from models import medication as medication_models
from models import quick_med as quick_med_models
import time
import socket

# 全局 socket 超时：防止 Turso/libsql 连接在网络抖动时无限阻塞，
# 否则会把整个 waitress 工作线程池拖死、导致服务器对任何请求都不响应。
socket.setdefaulttimeout(15)

app = Flask(__name__)
# 本地个人应用：禁用静态文件客户端缓存，改完前端刷新即可见，无需手动清缓存
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
# 本地个人应用：模板随文件改动自动重载，改 index.html 也无需重启服务
app.config['TEMPLATES_AUTO_RELOAD'] = True

# 一次性安全告警标记（未配置 HEALTHKIT_API_KEY 时）
_ingest_key_warned = False


@app.after_request
def _set_no_cache_headers(response):
    """禁止浏览器/Service Worker 缓存所有 GET JSON API 响应。

    动态数据（记录、Whoop 指标等）如果被缓存，会出现‘代码已更新但页面仍显示旧数据’
    的诡异现象。静态文件由 send_static_file 自行处理，不受影响。
    """
    if request.method == 'GET' and response.is_json:
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response


# ── 全局 JSON 错误处理 ──────────────────────────
# Flask 默认对未捕获异常返回 HTML 错误页（<!doctype html>...），前端 resp.json()
# 解析时只会报 "Unexpected token '<'"，把真实错误掩盖。对 /api/* 一律返回 JSON，
# 并把完整堆栈写进日志（Render 日志可见），前端也能显示真实 HTTP 状态码。
def _wants_json_error():
    return request.path.startswith('/api/')


@app.errorhandler(HTTPException)
def _http_exception(e):
    """4xx/5xx HTTP 异常：API 路径返回 JSON（含 404/405），其余保持默认页。"""
    if _wants_json_error():
        return jsonify({'error': e.description, 'status': e.code}), e.code
    return e


@app.errorhandler(Exception)
def _uncaught_exception(e):
    """未捕获异常：API 路径返回 JSON 500，非 API 保持 Flask 默认行为。"""
    app.logger.exception('Unhandled error on %s %s', request.method, request.path)
    if _wants_json_error():
        return jsonify({'error': f'服务器内部错误：{type(e).__name__}: {e}'}), 500
    return e


# ──────────────────────────────────────────────
#  Page route
# ──────────────────────────────────────────────

@app.route('/sw.js')
def service_worker():
    """Serve service worker from root scope (required for PWA)."""
    return app.send_static_file('sw.js')


@app.route('/')
def index():
    return render_template('index.html')


# ──────────────────────────────────────────────
#  Validation helpers
# ──────────────────────────────────────────────


def _created(record, entity='记录'):
    """Build the 201 response for a newly created record.

    Guards against a `null` body: jsonify(None) produces a valid HTTP 201
    whose body is the literal `null`, which the frontend happily pushes
    into its list and then crashes on when rendering. A create that could
    not confirm the write must fail loudly instead.
    """
    if record is None:
        return jsonify({
            'error': f'{entity}写入后未能确认保存，请重试',
            'status': 500,
        }), 500
    return jsonify(record), 201


def _validate_record_data(data):
    """Validate sleep record data. Returns (errors, cleaned_data)."""
    errors = []

    # Validate required fields
    required = ['record_date', 'sleep_time', 'wake_time', 'classification', 'sleep_quality']
    for field in required:
        if field not in data:
            errors.append(f'Missing required field: {field}')

    # Validate classification
    if 'classification' in data and data['classification'] not in ('early', 'late'):
        errors.append('classification must be "early" or "late"')

    # Validate sleep quality
    if 'sleep_quality' in data and data['sleep_quality'] not in ('good', 'average', 'poor'):
        errors.append('sleep_quality must be "good", "average", or "poor"')

    # Validate record_type if present
    if 'record_type' in data and data['record_type'] not in ('night', 'nap', 'segment'):
        errors.append('record_type must be "night", "nap", or "segment"')

    # Auto-clear sleep problems if quality is good
    if data.get('sleep_quality') == 'good':
        data['sleep_problems'] = []

    # Validate weight (optional, must be a reasonable positive number if provided)
    if 'weight' in data and data['weight'] is not None and data['weight'] != '':
        try:
            w = float(data['weight'])
            if w < 20 or w > 500:
                errors.append('weight must be between 20 and 500 kg')
        except (ValueError, TypeError):
            errors.append('weight must be a valid number')

    # Validate water_cups (optional, non-negative integer)
    if 'water_cups' in data and data['water_cups'] is not None and data['water_cups'] != '':
        try:
            cups = int(data['water_cups'])
            if cups < 0 or cups > 100:
                errors.append('water_cups must be between 0 and 100')
        except (ValueError, TypeError):
            errors.append('water_cups must be a valid integer')

    # Validate steps (optional, non-negative integer)
    if 'steps' in data and data['steps'] is not None and data['steps'] != '':
        try:
            s = int(data['steps'])
            if s < 0 or s > 200000:
                errors.append('steps must be between 0 and 200000')
        except (ValueError, TypeError):
            errors.append('steps must be a valid integer')

    # Validate activity_kcal (optional, manual entry — movement energy in kcal)
    if 'activity_kcal' in data and data['activity_kcal'] is not None and data['activity_kcal'] != '':
        try:
            v = float(data['activity_kcal'])
            if v < 0 or v > 10000:
                errors.append('activity_kcal must be between 0 and 10000')
        except (ValueError, TypeError):
            errors.append('activity_kcal must be a valid number')

    # Validate distance_km (optional, manual entry — movement distance in km)
    if 'distance_km' in data and data['distance_km'] is not None and data['distance_km'] != '':
        try:
            v = float(data['distance_km'])
            if v < 0 or v > 500:
                errors.append('distance_km must be between 0 and 500')
        except (ValueError, TypeError):
            errors.append('distance_km must be a valid number')

    # Validate device_score (optional, smart bracelet sleep score, 0-100)
    if 'device_score' in data and data['device_score'] is not None and data['device_score'] != '':
        try:
            s = int(data['device_score'])
            if s < 0 or s > 100:
                errors.append('device_score must be between 0 and 100')
        except (ValueError, TypeError):
            errors.append('device_score must be a valid integer')

    # Validate sleep problems when quality is not good
    if data.get('sleep_quality') in ('average', 'poor'):
        problems = data.get('sleep_problems', [])
        if not problems:
            errors.append('sleep_problems is required when quality is average or poor')
        else:
            valid_problems = {'insomnia', 'dreams', 'sweats', 'waking', 'early_waking'}
            for p in problems:
                if p not in valid_problems:
                    errors.append(f'Invalid sleep problem: {p}')
                    break

    return errors


# ──────────────────────────────────────────────
#  CRUD: /api/records
# ──────────────────────────────────────────────

@app.route('/api/records', methods=['GET'])
def list_records():
    """List all records, optionally filtered by date range or specific date."""
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    date = request.args.get('date')
    records = models.get_all_records(from_date=from_date, to_date=to_date, date=date)
    return jsonify(records)


@app.route('/api/records/<int:record_id>', methods=['GET'])
def get_record(record_id):
    """Get a single record by ID."""
    record = models.get_record_by_id(record_id)
    if record is None:
        return jsonify({'error': 'Record not found'}), 404
    return jsonify(record)


def _auto_attach_activity(record):
    """创建/更新睡眠记录后，steps/distance_km/activity_kcal 缺失时从 Whoop 当日行自动补齐。

    手动值永远优先（只填 None）；distance_km 按步幅 0.67m 估算；
    activity_kcal 由 Whoop 全天总消耗 kilojoule 换算（kJ ÷ 4.184，含基础代谢）。
    与 whoop.sync.auto_attach_activity（同步期批量回填）构成双保险，
    用户无需在表单里看预填后再手动保存一遍。
    """
    if not record or (record.get('record_type') and record['record_type'] != 'night'):
        return record
    if (record.get('steps') is not None and record.get('distance_km') is not None
            and record.get('activity_kcal') is not None):
        return record
    d = record.get('record_date')
    if not d:
        return record
    from whoop.sync import STRIDE_M
    conn = get_connection()
    try:
        wd = conn.execute(
            "SELECT steps, kilojoule FROM whoop_daily_metrics WHERE record_date=?", (d,)).fetchone()
        whoop_steps = wd["steps"] if wd else None
        whoop_kj = wd["kilojoule"] if wd else None
    finally:
        conn.close()
    steps = record['steps'] if record.get('steps') is not None else whoop_steps
    patch = {}
    if record.get('steps') is None and whoop_steps is not None:
        patch['steps'] = int(whoop_steps)
    if record.get('distance_km') is None and steps is not None:
        patch['distance_km'] = round(float(steps) * STRIDE_M / 1000.0, 1)
    if record.get('activity_kcal') is None and whoop_kj is not None:
        patch['activity_kcal'] = round(float(whoop_kj) / 4.184)
    if not patch:
        return record
    return models.update_record_by_id(record['id'], patch)


@app.route('/api/records', methods=['POST'])
def create_record():
    """Create a new sleep record. Multiple records per date are allowed."""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body must be JSON'}), 400

    errors = _validate_record_data(data)
    if errors:
        return jsonify({'error': errors[0]}), 400

    record = models.create_record(data)
    record = _auto_attach_activity(record)
    return _created(record, '睡眠记录')


@app.route('/api/records/<int:record_id>', methods=['PUT'])
def update_record(record_id):
    """Update an existing sleep record by ID."""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body must be JSON'}), 400

    errors = _validate_record_data(data)
    if errors:
        return jsonify({'error': errors[0]}), 400

    record = models.update_record_by_id(record_id, data)
    if record is None:
        return jsonify({'error': 'Record not found'}), 404
    record = _auto_attach_activity(record)
    return jsonify(record)


@app.route('/api/records/<int:record_id>', methods=['DELETE'])
def delete_record(record_id):
    """Delete a sleep record by ID."""
    deleted = models.delete_record_by_id(record_id)
    if not deleted:
        return jsonify({'error': 'Record not found'}), 404
    return '', 204


# ──────────────────────────────────────────────
#  Reports & Stats
# ──────────────────────────────────────────────
#  Period-aware reports live under /api/reports/<period>/<date>
#  (see lower in this file). The legacy /api/report route was retired when
#  the standalone "睡眠分析报告" card was merged into the report center.


@app.route('/api/stats', methods=['GET'])
def get_stats():
    """Return quick dashboard statistics."""
    days = request.args.get('days', 30, type=int)
    stats = get_quick_stats(days=days)
    return jsonify(stats)


# ──────────────────────────────────────────────
#  Meal (Diet) CRUD: /api/meals
# ──────────────────────────────────────────────


def _validate_meal_data(data):
    """Validate meal record data. Returns (errors, cleaned_data)."""
    errors = []

    # Validate required fields
    required = ['meal_date', 'meal_type', 'meal_time']
    for field in required:
        if field not in data:
            errors.append(f'Missing required field: {field}')

    # Validate meal_type
    if 'meal_type' in data and data['meal_type'] not in ('breakfast', 'lunch', 'dinner', 'snack'):
        errors.append('meal_type must be "breakfast", "lunch", "dinner", or "snack"')

    # Validate meal_quantity
    if 'meal_quantity' in data and data['meal_quantity'] not in ('light', 'normal', 'heavy'):
        errors.append('meal_quantity must be "light", "normal", or "heavy"')

    # Validate health_rating
    if 'health_rating' in data and data['health_rating'] not in ('good', 'average', 'poor'):
        errors.append('health_rating must be "good", "average", or "poor"')

    # Validate nutrition numbers (all optional; null/'' means "not recorded")
    NUMBER_RANGES = {
        'calorie_kcal': (0, 5000),
        'protein_g': (0, 500),
        'fat_g': (0, 500),
        'carbs_g': (0, 500),
    }
    for field, (lo, hi) in NUMBER_RANGES.items():
        if field in data and data[field] is not None and data[field] != '':
            try:
                v = float(data[field])
                if v < lo or v > hi:
                    errors.append(f'{field} must be between {lo} and {hi}')
            except (ValueError, TypeError):
                errors.append(f'{field} must be a number')

    if 'health_score' in data and data['health_score'] is not None and data['health_score'] != '':
        try:
            s = float(data['health_score'])
            if s < 0 or s > 10:
                errors.append('health_score must be between 0 and 10')
        except (ValueError, TypeError):
            errors.append('health_score must be a number')

    # dining_location / cooking_method (v15): free text from the option
    # groups, just cap the length so a rogue client can't stuff megabytes in.
    # cooking_method is multi-select since v21 (values joined by '、'), so it
    # gets a wider cap than the single-select location.
    for field, limit in (('dining_location', 50), ('cooking_method', 200)):
        if field in data and data[field] is not None:
            if not isinstance(data[field], str):
                errors.append(f'{field} must be a string')
            elif len(data[field]) > limit:
                errors.append(f'{field} must be at most {limit} characters')

    # client_request_id (v21): 前端生成的保存幂等键，只做形状校验——
    # 超长或非字符串直接拒绝，避免把垃圾写进唯一索引列。
    cid = data.get('client_request_id')
    if cid is not None and cid != '':
        if not isinstance(cid, str):
            errors.append('client_request_id must be a string')
        elif len(cid) > 64:
            errors.append('client_request_id must be at most 64 characters')

    return errors


@app.route('/api/meals', methods=['GET'])
def list_meals():
    """List all meal records, optionally filtered by date range or specific date."""
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    date = request.args.get('date')
    meals = meal_models.get_all_meals(from_date=from_date, to_date=to_date, date=date)
    # Attach image metadata for each meal (no BLOBs to keep the list payload light).
    # Batch into ONE query — a per-meal get_meal_images() here caused an N+1
    # that made this endpoint take ~35s against the remote DB.
    if meals:
        images_by_meal = meal_models.get_meals_images_batch([m['id'] for m in meals])
        for m in meals:
            m['images'] = images_by_meal.get(m['id'], [])
    return jsonify(meals)


@app.route('/api/meals/<int:meal_id>', methods=['GET'])
def get_meal(meal_id):
    """Get a single meal record by ID."""
    meal = meal_models.get_meal_by_id(meal_id)
    if meal is None:
        return jsonify({'error': 'Meal record not found'}), 404
    meal['images'] = meal_models.get_meal_images(meal_id)
    return jsonify(meal)


@app.route('/api/meals', methods=['POST'])
def create_meal():
    """Create a new meal record.

    Two request shapes are supported:
    - JSON only (back-compat):  Content-Type: application/json with the meal
      fields in the body.
    - multipart with images:    Content-Type: multipart/form-data, with a
      'payload' field containing the same JSON stringified, plus 'before' and
      'after' multipart file parts. Saved into meal_images with role=before/after.
    """
    images = []
    if request.content_type and 'multipart/form-data' in request.content_type:
        payload = request.form.get('payload')
        if not payload:
            return jsonify({'error': 'multipart form must include a "payload" field with the meal JSON'}), 400
        try:
            data = json.loads(payload)
        except Exception as e:
            return jsonify({'error': f'payload 不是合法 JSON: {e}'}), 400
        images = _collect_meal_image_files(request)
    else:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Request body must be JSON'}), 400

    errors = _validate_meal_data(data)
    if errors:
        return jsonify({'error': errors[0]}), 400

    meal = meal_models.create_meal(data)
    if meal is None:
        return _created(None, '餐食记录')
    # 幂等重投（同一 client_request_id 的第二次 POST）：这一行是上一次已经
    # 写好的，照片也挂过了，再 add 一遍就会让同一张照片出现两份。
    replayed = bool(meal.pop('_replayed', False))
    if images and meal.get('id') and not replayed:
        ids = meal_models.add_meal_images(meal['id'], images)
        meal['images'] = meal_models.get_meal_images(meal['id'])
        meal['image_ids'] = ids
    elif replayed and meal.get('id'):
        meal['images'] = meal_models.get_meal_images(meal['id'])
    else:
        meal['images'] = []
    return _created(meal, '餐食记录')


@app.route('/api/meals/<int:meal_id>', methods=['PUT'])
def update_meal(meal_id):
    """Update an existing meal record by ID.

    Same dual-shape contract as POST. When the request carries images, any
    previously stored photos for this meal are replaced by the new set (i.e.
    PUT is full-replace for photos, mirroring the meal-record replace).
    """
    images = []
    if request.content_type and 'multipart/form-data' in request.content_type:
        payload = request.form.get('payload')
        if not payload:
            return jsonify({'error': 'multipart form must include a "payload" field with the meal JSON'}), 400
        try:
            data = json.loads(payload)
        except Exception as e:
            return jsonify({'error': f'payload 不是合法 JSON: {e}'}), 400
        images = _collect_meal_image_files(request)
    else:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Request body must be JSON'}), 400

    errors = _validate_meal_data(data)
    if errors:
        return jsonify({'error': errors[0]}), 400

    meal = meal_models.update_meal_by_id(meal_id, data)
    if meal is None:
        return jsonify({'error': 'Meal record not found'}), 404

    if request.content_type and 'multipart/form-data' in request.content_type:
        # If the request carried image files (any channel), replace photos.
        # Otherwise leave existing photos untouched so callers can update text
        # without dropping the gallery.
        if images:
            meal_models.replace_meal_images(meal_id, images)
        meal['images'] = meal_models.get_meal_images(meal_id)
    else:
        meal['images'] = meal_models.get_meal_images(meal_id)
    return jsonify(meal)


@app.route('/api/meals/<int:meal_id>', methods=['DELETE'])
def delete_meal(meal_id):
    """Delete a meal record by ID."""
    deleted = meal_models.delete_meal_by_id(meal_id)
    if not deleted:
        return jsonify({'error': 'Meal record not found'}), 404
    return '', 204


# ── Meal options (v15): user-extensible 用餐地点/制作方式 radio options ──


@app.route('/api/meal-options', methods=['GET'])
def list_meal_options():
    """Return the radio options for the meal form, grouped by type."""
    return jsonify(meal_models.get_meal_options())


@app.route('/api/meal-options', methods=['POST'])
def create_meal_option():
    """Add a custom option to one of the two radio groups.

    Body: {"option_type": "location"|"method", "option_value": "..."}
    Idempotent: posting an existing value returns 200 with the existing row.
    """
    data = request.get_json(silent=True) or {}
    option_type = (data.get('option_type') or '').strip()
    option_value = (data.get('option_value') or '').strip()
    if option_type not in ('location', 'method'):
        return jsonify({'error': 'option_type must be "location" or "method"'}), 400
    if not option_value:
        return jsonify({'error': 'option_value is required'}), 400
    if len(option_value) > 50:
        return jsonify({'error': 'option_value must be at most 50 characters'}), 400
    option, created = meal_models.add_meal_option(option_type, option_value)
    return jsonify(option), (201 if created else 200)


@app.route('/api/meal-options/orphans', methods=['GET'])
def list_orphan_option_values():
    """Return option values/segments present in meal_records but missing from
    meal_options. These orphans never match an exact rename, which is why a
    rename can appear to "have no effect". The UI uses this to prompt the user
    to confirm folding them into a rename."""
    return jsonify(meal_models.find_orphan_values())


@app.route('/api/meal-options/<int:option_id>', methods=['DELETE'])
def delete_meal_option(option_id):
    """Delete a custom option by ID."""
    deleted = meal_models.delete_meal_option(option_id)
    if not deleted:
        return jsonify({'error': 'Option not found'}), 404
    return '', 204


@app.route('/api/meal-options/<int:option_id>', methods=['PUT'])
def update_meal_option(option_id):
    """Rename a meal option and cascade the rename into meal_records.

    Body: {"option_value": "...", "merge_values": ["legacy", "spellings"]}.
    Returns the updated option plus how many historical meal records were
    re-pointed to the new label. merge_values (optional) additionally folds
    any orphan spellings the user confirmed into the rename.
    """
    data = request.get_json(silent=True) or {}
    option_value = (data.get('option_value') or '').strip()
    merge_values = data.get('merge_values') or []
    if not isinstance(merge_values, list):
        merge_values = []
    if not option_value:
        return jsonify({'error': 'option_value is required'}), 400
    if len(option_value) > 50:
        return jsonify({'error': 'option_value must be at most 50 characters'}), 400
    try:
        option, renamed = meal_models.rename_meal_option(option_id, option_value, merge_values)
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    if option is None:
        return jsonify({'error': 'Option not found'}), 404
    return jsonify({'option': option, 'renamed_meals': renamed})


# ── Meal photos: convert-image fallback + persistent image stream ──


def _collect_meal_image_files(req, max_bytes=10 * 1024 * 1024):
    """Read staged before/after multipart files from the request.

    Each item: { image_blob, mime_type, role, original_filename,
                 width, height, byte_size }. Decode is left to the consumer
    (nutrition._to_jpeg_bytes) so HEIC is normalised at use-time, not at
    upload-time — that keeps the DB schema simple and lets us re-encode
    transparently if pillow-heif is later upgraded.
    """
    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = True

    items = []
    for role in ('before', 'after'):
        for f in req.files.getlist(role):
            if not f or not f.filename:
                continue
            blob = f.read()
            if not blob or len(blob) > max_bytes:
                continue
            mime = (f.mimetype or '').lower() or 'image/jpeg'
            item = {
                'image_blob': blob,
                'mime_type': mime,
                'role': role,
                'original_filename': f.filename,
                'byte_size': len(blob),
            }
            # Try to read dimensions cheaply for storage convenience.
            try:
                from io import BytesIO
                im = Image.open(BytesIO(blob))
                im.load()
                item['width'], item['height'] = im.size
            except Exception:
                pass
            items.append(item)
    return items


@app.route('/api/meals/convert-image', methods=['POST'])
def convert_meal_image():
    """Accept a single image file (often HEIC) and return its JPEG form as a
    base64 data URL. The frontend uses this for instant HEIC thumbnail preview
    on browsers that can't render HEIC natively (Chrome/Edge). The original
    bytes are NOT persisted here — that happens later when the user saves the
    meal with the photos attached.
    """
    f = request.files.get('image')
    if not f or not f.filename:
        return jsonify({'error': '未收到图片文件'}), 400
    raw = f.read()
    if not raw:
        return jsonify({'error': '图片数据为空'}), 400
    if len(raw) > 10 * 1024 * 1024:
        return jsonify({'error': '图片过大（上限 10MB）'}), 400

    jpeg_bytes, err = nutrition._to_jpeg_bytes(raw)
    if err:
        return jsonify({'error': err}), 502

    b64 = base64.b64encode(jpeg_bytes).decode('ascii')
    return jsonify({
        'ok': True,
        'data_url': f'data:image/jpeg;base64,{b64}',
        'mime_type': 'image/jpeg',
        'byte_size': len(jpeg_bytes),
    })


@app.route('/api/meals/<int:meal_id>/images/<int:image_id>', methods=['GET'])
def serve_meal_image(meal_id, image_id):
    """Stream a stored meal image as raw bytes with the correct content-type.

    Uses Flask's Response so the browser can natively display JPEG/HEIC/PNG
    without further conversion. Note: non-Safari browsers won't be able to
    render HEIC bytes here either — they need a JPEG. The frontend requests
    JPEG via /api/meals/<id>/images/<img_id>?format=jpeg in that case.
    """
    row = meal_models.get_meal_image_blob(image_id)
    if row is None:
        return jsonify({'error': '图片不存在'}), 404
    blob, mime_type, original_filename = row

    # Optional format override: lets the frontend force JPEG so Chrome/Edge
    # can preview HEIC photos without depending on browser codec support.
    fmt = (request.args.get('format') or '').lower()
    if fmt == 'jpeg':
        jpeg_bytes, err = nutrition._to_jpeg_bytes(blob)
        if err:
            return jsonify({'error': err}), 502
        blob = jpeg_bytes
        mime_type = 'image/jpeg'

    from flask import Response
    headers = {
        'Content-Type': mime_type or 'image/jpeg',
        'Cache-Control': 'private, max-age=600',
    }
    if original_filename:
        # 原始文件名可能是中文（如「粘贴-131506-1.jpg」）。waitress 发送 header
        # 时按 latin-1 编码，中文无法编码会直接抛 UnicodeEncodeError → 500，
        # 导致整条图片响应失败、前端裂图。用 RFC 5987 的 filename*=UTF-8''...
        # 编码携带原始名，同时给一个 ASCII 兜底文件名。
        from urllib.parse import quote
        try:
            ascii_fn = original_filename.encode('ascii')
        except (UnicodeEncodeError, AttributeError):
            ascii_fn = b'image.jpg'
        filename_star = quote(original_filename, safe='')
        headers['Content-Disposition'] = (
            f"inline; filename=\"{ascii_fn.decode('ascii')}\"; filename*=UTF-8''{filename_star}"
        )
    return Response(blob, headers=headers)


@app.route('/api/meals/analyze', methods=['POST'])
def analyze_meal():
    """Estimate nutrition for a meal from its text description.

    Read-only: returns an estimate for the user to review and edit before it
    is ever persisted. Nothing is written here — saving goes through the
    normal POST/PUT /api/meals routes.

    Route is declared before /api/meals/<int:meal_id> would matter only for
    GET; this is POST-only so there is no ambiguity either way.
    """
    data = request.get_json(silent=True) or {}

    meal_type = data.get('meal_type', '')
    if meal_type and meal_type not in ('breakfast', 'lunch', 'dinner', 'snack'):
        return jsonify({'error': 'meal_type 取值无效'}), 400

    # The model round-trip takes several seconds; a second click would just
    # duplicate the cost. The frontend disables the button, this is the
    # backstop for programmatic callers.
    try:
        result = nutrition.analyze_meal(
            meal_name=data.get('meal_name', ''),
            meal_content=data.get('meal_content', ''),
            meal_quantity=data.get('meal_quantity') or 'normal',
            meal_type=meal_type,
        )
    except Exception as e:
        # Defensive backstop: nutrition.analyze_meal is meant to never raise,
        # but if anything escapes we return a friendly 502 instead of a 500.
        return jsonify({'error': f'AI 估算失败：{e}'}), 502

    if not result.get('ok'):
        # 502 rather than 500: the failure is upstream (LLM/credentials),
        # not a bug in our handler, and the message is user-facing.
        return jsonify({'error': result.get('error', 'AI 估算失败')}), 502

    return jsonify(result['data'])


@app.route('/api/meals/analyze-image', methods=['POST'])
def meal_analyze_image():
    """Estimate nutrition for a meal from a photo (multipart/form-data).

    Read-only, mirrors /api/meals/analyze: returns an estimate for the user to
    review before persisting. Expects an 'image' file plus optional form fields
    'meal_name' / 'meal_type' / 'meal_quantity'. The image is used for
    recognition only — it is not stored here.
    """
    upload = request.files.get('image')
    if not upload or not upload.filename:
        return jsonify({'error': '未收到图片文件'}), 400

    raw = upload.read()
    if len(raw) == 0:
        return jsonify({'error': '图片为空'}), 400
    if len(raw) > 10 * 1024 * 1024:
        return jsonify({'error': '图片过大（上限 10MB）'}), 413

    meal_type = request.form.get('meal_type', '')
    if meal_type and meal_type not in ('breakfast', 'lunch', 'dinner', 'snack'):
        return jsonify({'error': 'meal_type 取值无效'}), 400

    try:
        result = nutrition.analyze_meal_image(
            raw,
            meal_name=request.form.get('meal_name', ''),
            meal_quantity=request.form.get('meal_quantity') or 'normal',
            meal_type=meal_type,
        )
    except Exception as e:
        # Defensive backstop: nutrition.analyze_meal_image is meant to never
        # raise, but if anything escapes we return a friendly 502.
        return jsonify({'error': f'图片分析失败：{e}'}), 502

    if not result.get('ok'):
        return jsonify({'error': result.get('error', '图片分析失败')}), 502

    return jsonify(result['data'])


@app.route('/api/meals/analyze-images', methods=['POST'])
def meal_analyze_images():
    """Estimate nutrition from before/after meal photos (multipart/form-data).

    Accepts multiple 'before' files and optional multiple 'after' files.
    Read-only, mirrors /api/meals/analyze: returns an estimate for review
    before persisting. Also tolerates a single 'image' field (single-photo
    path) for backwards compatibility.
    """
    before = [
        f.read() for f in request.files.getlist('before')
        if f and f.filename
    ]
    after = [
        f.read() for f in request.files.getlist('after')
        if f and f.filename
    ]
    if not before and not after:
        single = request.files.get('image')
        if single and single.filename:
            before = [single.read()]

    before = [b for b in before if b and len(b) <= 10 * 1024 * 1024]
    after = [b for b in after if b and len(b) <= 10 * 1024 * 1024]
    if not before and not after:
        return jsonify({'error': '未收到图片文件'}), 400

    meal_type = request.form.get('meal_type', '')
    if meal_type and meal_type not in ('breakfast', 'lunch', 'dinner', 'snack'):
        return jsonify({'error': 'meal_type 取值无效'}), 400

    try:
        result = nutrition.analyze_meal_images(
            before, after,
            meal_name=request.form.get('meal_name', ''),
            meal_quantity=request.form.get('meal_quantity') or 'normal',
            meal_type=meal_type,
        )
    except Exception as e:
        # Defensive backstop: nutrition.analyze_meal_images is meant to never
        # raise, but if anything escapes we return a friendly 502.
        return jsonify({'error': f'图片分析失败：{e}'}), 502

    if not result.get('ok'):
        return jsonify({'error': result.get('error', '图片分析失败')}), 502

    return jsonify(result['data'])


@app.route('/api/meals/nutrition/summary', methods=['GET'])
def meal_nutrition_summary():
    """Aggregate nutrition totals over a date range (or a single date).

    Returns {"summary": null} when none of the meals in range carry numeric
    nutrition data, so the UI can show an empty state instead of a row of
    misleading zeros.
    """
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    date = request.args.get('date')

    try:
        meals = meal_models.get_all_meals(from_date=from_date, to_date=to_date, date=date)
    except Exception as e:
        return jsonify({'error': f'读取餐食记录失败：{e}'}), 500

    summary = nutrition.summarize(meals)
    return jsonify({'summary': summary, 'meal_count': len(meals)})


# ──────────────────────────────────────────────
#  Cross-day daily brief (yesterday diet + this morning metrics)
# ──────────────────────────────────────────────

def _today_local():
    """Server-local today as YYYY-MM-DD (fallback only; the UI passes its own)."""
    from datetime import date as _d
    return _d.today().isoformat()


def _sleep_minutes(rec):
    """Minutes between sleep_time and wake_time, or None when unavailable."""
    st = rec.get('sleep_time')
    wt = rec.get('wake_time')
    if not st or not wt:
        return None
    try:
        from datetime import datetime as _dt
        a = _dt.fromisoformat(st)
        b = _dt.fromisoformat(wt)
        return max(0, int((b - a).total_seconds() // 60))
    except Exception:
        return None


def _extract_morning(date_str):
    """Pull this-morning body metrics from the sleep_records for `date_str`."""
    records = models.get_all_records(date=date_str)
    if not records:
        return {'weight': None, 'water_cups': None, 'steps': None,
                'sleep_minutes': None, 'sleep_quality': None,
                'sleep_problems': [], 'dream_journal': ''}
    # Weight / water / steps live on the night record (per schema v4).
    night = next((r for r in records if r.get('record_type') == 'night'), records[0])
    # sleep_problems is stored as JSON; get_all_records already parses it to a
    # list, but guard against a raw string / None just in case.
    sp = night.get('sleep_problems')
    if isinstance(sp, str):
        try:
            sp = json.loads(sp)
        except Exception:
            sp = []
    if not isinstance(sp, list):
        sp = []
    return {
        'weight': night.get('weight'),
        'water_cups': night.get('water_cups'),
        'steps': night.get('steps'),
        'sleep_minutes': _sleep_minutes(night),
        'sleep_quality': night.get('sleep_quality'),
        'sleep_problems': sp,
        'dream_journal': (night.get('dream_journal') or '').strip(),
    }


def _compute_7d_trends(date_str):
    """7-day rolling summary for body metrics — gives the LLM real
    longitudinal context (not just a single point in time).

    Returns a dict like:
        {'weight': {'mean': 66.3, 'min': 65.7, 'max': 66.9, 'n': 6, 'delta_kg': -0.5,
                    'trend': 'down'},
         'water_cups': {...},
         'steps': {...},
         'sleep_minutes': {...}}
    """
    from datetime import date as _d, timedelta as _td
    try:
        d0 = _d.fromisoformat(date_str)
    except ValueError:
        return {}
    since = (d0 - _td(days=6)).isoformat()

    rows = models.get_all_records(from_date=since, to_date=date_str) or []
    by_field = {'weight': [], 'water_cups': [], 'steps': [], 'sleep_minutes': []}
    for r in rows:
        if r.get('record_type') != 'night':
            continue
        if r.get('weight') is not None:
            by_field['weight'].append((r['record_date'], float(r['weight'])))
        if r.get('water_cups') is not None:
            by_field['water_cups'].append((r['record_date'], int(r['water_cups'])))
        if r.get('steps') is not None:
            by_field['steps'].append((r['record_date'], int(r['steps'])))
        sm = _sleep_minutes(r)
        if sm:
            by_field['sleep_minutes'].append((r['record_date'], sm))

    out = {}
    for k, pts in by_field.items():
        if len(pts) < 2:
            continue
        pts.sort(key=lambda x: x[0])
        vals = [v for _, v in pts]
        first, last = vals[0], vals[-1]
        delta = last - first
        # crude trend label: |delta|/n > 5% of mean → "up"/"down"
        mean = sum(vals) / len(vals)
        ratio = (abs(delta) / mean) if mean else 0
        if ratio < 0.05:
            trend = 'flat'
        elif delta > 0:
            trend = 'up'
        else:
            trend = 'down'
        out[k] = {
            'mean': round(mean, 2),
            'min': round(min(vals), 2),
            'max': round(max(vals), 2),
            'n': len(vals),
            'delta': round(delta, 2),
            'trend': trend,
        }
    return out


def _profile_defaults():
    """Minimal user profile for the LLM context.

    Reads from env vars if set, else falls back to neutral defaults. Kept
    in-process (not in DB) because we don't have a profile schema yet.
    """
    return {
        'age': int(os.environ.get('USER_AGE', '0') or 0) or None,
        'sex': os.environ.get('USER_SEX') or None,
        'height_cm': float(os.environ.get('USER_HEIGHT_CM', '0') or 0) or None,
        'goal': os.environ.get('USER_GOAL') or None,         # 'lose_fat' | 'maintain' | 'gain_muscle'
        'activity_level': os.environ.get('USER_ACTIVITY') or None,  # 'sedentary' | 'light' | 'moderate' | 'active'
    }


def _antidepressant_streak(date_str):
    """Consecutive days ending at `date_str` with ≥1 antidepressant logged.

    Counts backwards from the given day and stops at the first gap — this is
    the "连服 X 天" figure we feed the LLM so it can contextualise SSRI /
    TCM-antidepressant effects against the sleep/recovery trend.
    """
    from datetime import date as _d, timedelta as _td
    try:
        d0 = _d.fromisoformat(date_str)
    except ValueError:
        return 0
    streak = 0
    conn = get_connection()
    try:
        while True:
            n = conn.execute(
                "SELECT COUNT(*) FROM medication_records "
                "WHERE record_date = ? AND category = 'antidepressant'",
                (d0.isoformat(),),
            ).fetchone()[0]
            if n >= 1:
                streak += 1
                d0 -= _td(days=1)
            else:
                break
    finally:
        conn.close()
    return streak


def _medication_context(date_str):
    """Roll up today's medication log for the LLM briefs.

    Returns {summary, first_date, streak_days} or an all-empty equivalent.
    Never raises — a broken med read must not kill the AI brief.
    """
    summary = None
    first_date = None
    streak_days = 0
    try:
        summary = medication_models.get_daily_medication_summary(date_str)
    except Exception:
        summary = None
    try:
        conn = get_connection()
        row = conn.execute("SELECT MIN(record_date) FROM medication_records").fetchone()
        conn.close()
        if row and row[0]:
            first_date = row[0]
            streak_days = _antidepressant_streak(date_str)
    except Exception:
        pass
    return {
        'summary': summary,
        'first_date': first_date,
        'streak_days': streak_days,
    }


@app.route('/api/daily-brief', methods=['GET'])
def daily_brief():
    """Cross-day health brief: yesterday's diet paired with this morning's
    body metrics (weight / water / steps / sleep), interpreted by the LLM.
    """
    date = request.args.get('date') or _today_local()
    from datetime import date as _d, timedelta as _td
    try:
        d0 = _d.fromisoformat(date)
    except ValueError:
        return jsonify({'error': 'date 参数格式应为 YYYY-MM-DD'}), 400

    yesterday = (d0 - _td(days=1)).isoformat()

    try:
        meals = meal_models.get_all_meals(date=yesterday)
    except Exception as e:
        return jsonify({'error': f'读取饮食记录失败：{e}'}), 500

    meal_summary = nutrition.summarize(meals)
    morning = _extract_morning(date)
    trends = _compute_7d_trends(date)
    profile = _profile_defaults()

    try:
        result = nutrition.daily_brief(yesterday, date, meal_summary, morning,
                                      trends=trends, profile=profile,
                                      medication=_medication_context(date),
                                      dream_journal=morning.get('dream_journal'),
                                      sleep_problems=morning.get('sleep_problems'))
    except Exception as e:
        return jsonify({'error': f'生成简报失败：{e}'}), 500

    if not result.get('ok'):
        return jsonify({'error': result.get('error', '生成失败')}), 502

    brief_text = (result['data']['brief'] or '').strip()

    # Persist the freshly generated brief as the conversation's first turn so
    # it survives page refresh / device switch / date switch. Skip when this
    # date already has history (avoid duplicating the original summary).
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT COUNT(*) FROM brief_chat_messages "
            "WHERE brief_date = ? AND role = 'assistant'",
            (date,)
        ).fetchone()
        if brief_text and row and row[0] == 0:
            conn.execute(
                "INSERT INTO brief_chat_messages (brief_date, role, content) "
                "VALUES (?, 'assistant', ?)",
                (date, brief_text),
            )
            conn.commit()
    except Exception as e:
        # Persistence must never break the visible brief.
        print(f"[daily-brief] persist first turn failed: {e}", file=sys.stderr)

    return jsonify({
        'date': date,
        'diet_date': yesterday,
        'meal_summary': meal_summary,
        'morning': morning,
        'brief': brief_text,
    })


@app.route('/api/daily-brief/chat', methods=['GET'])
def daily_brief_chat_list():
    """Return the persisted chat history for a given brief date.

    Frontend uses this to restore the conversation after a page refresh or
    device switch. Newest messages last; the 'brief' field is the most
    recent first turn's assistant reply (i.e. the original summary) so
    'previous_brief' can be reconstructed on the client.
    """
    date = (request.args.get('date') or _today_local()).strip()
    rows = get_connection().execute(
        "SELECT id, role, content, created_at FROM brief_chat_messages "
        "WHERE brief_date = ? ORDER BY id ASC",
        (date,)
    ).fetchall()
    history = [{'id': r[0], 'role': r[1], 'content': r[2], 'created_at': r[3]} for r in rows]
    return jsonify({'date': date, 'history': history})


@app.route('/api/daily-brief/chat', methods=['POST'])
def daily_brief_chat():
    """Continue the cross-day brief as a conversation.

    The client sends the current date, the previously generated brief, and
    the user's follow-up message. The server re-fetches the underlying data
    so the reply is always grounded in the latest records.

    Persistence (v17+): every turn is stored in `brief_chat_messages` so
    the thread survives page reloads. The previous N turns are loaded from
    the database and passed to the model as conversation history.
    """
    body = request.get_json(silent=True) or {}
    date = body.get('date') or _today_local()
    user_message = (body.get('user_message') or '').strip()
    previous_brief = (body.get('previous_brief') or '').strip()

    if not user_message:
        return jsonify({'error': 'user_message 不能为空'}), 400
    if not previous_brief:
        return jsonify({'error': '请先生成昨日汇总，再开始对话。'}), 400

    from datetime import date as _d, timedelta as _td
    try:
        d0 = _d.fromisoformat(date)
    except ValueError:
        return jsonify({'error': 'date 参数格式应为 YYYY-MM-DD'}), 400

    yesterday = (d0 - _td(days=1)).isoformat()

    # ── Load history from DB (v17+ persistence) ──
    # Prefer DB-stored history; fall back to client-supplied list if DB empty
    # (e.g. first message right after the brief was just generated).
    conn = get_connection()
    db_rows = conn.execute(
        "SELECT role, content FROM brief_chat_messages WHERE brief_date = ? ORDER BY id ASC",
        (date,)
    ).fetchall()
    history = [{'role': r[0], 'content': r[1]} for r in db_rows]
    if not history:
        raw_history = body.get('history')
        if isinstance(raw_history, list):
            for turn in raw_history:
                if not isinstance(turn, dict):
                    continue
                role = turn.get('role')
                content = (turn.get('content') or '').strip()
                if role in ('user', 'assistant') and content:
                    history.append({'role': role, 'content': content[:2000]})
    history = history[-20:]  # wider context window now that we have DB

    # ── Persist the new user turn before the model runs (so even a 5xx mid-flight
    #    leaves a recoverable trail). Wrap in a savepoint so a DB blip
    #    doesn't fail the whole endpoint.
    try:
        conn.execute(
            "INSERT INTO brief_chat_messages (brief_date, role, content) VALUES (?, ?, ?)",
            (date, 'user', user_message[:4000]),
        )
        conn.commit()
    except Exception as e:
        print(f"[brief_chat] failed to persist user turn: {e}")

    try:
        meals = meal_models.get_all_meals(date=yesterday)
    except Exception as e:
        return jsonify({'error': f'读取饮食记录失败：{e}'}), 500

    meal_summary = nutrition.summarize(meals)
    morning = _extract_morning(date)
    # 7-day rolling trend block — gives the model real longitudinal context
    trends = _compute_7d_trends(date)
    profile = _profile_defaults()

    try:
        result = nutrition.chat_brief(
            yesterday, date, meal_summary, morning, previous_brief, user_message,
            history=history,
            trends=trends,
            profile=profile,
            medication=_medication_context(date),
            dream_journal=morning.get('dream_journal'),
            sleep_problems=morning.get('sleep_problems'),
        )
    except Exception as e:
        return jsonify({'error': f'生成回复失败：{e}'}), 500

    if not result.get('ok'):
        return jsonify({'error': result.get('error', '生成失败')}), 502

    reply_text = result['data']['brief']

    # ── Persist the assistant reply (best-effort) ──
    try:
        conn.execute(
            "INSERT INTO brief_chat_messages (brief_date, role, content) VALUES (?, ?, ?)",
            (date, 'assistant', reply_text[:4000]),
        )
        conn.commit()
    except Exception as e:
        print(f"[brief_chat] failed to persist assistant turn: {e}")

    # Re-read full history so the client doesn't have to merge optimistically
    full_rows = conn.execute(
        "SELECT id, role, content, created_at FROM brief_chat_messages WHERE brief_date = ? ORDER BY id ASC",
        (date,),
    ).fetchall()
    full_history = [{'id': r[0], 'role': r[1], 'content': r[2], 'created_at': r[3]} for r in full_rows]

    return jsonify({
        'date': date,
        'diet_date': yesterday,
        'reply': reply_text,
        'history': full_history,
    })


# ──────────────────────────────────────────────
#  Daily Combined Report (sleep + AI brief)
# ──────────────────────────────────────────────


def _compute_daily_sleep_summary(date_str):
    """Return a structured sleep summary for a single date."""
    from datetime import datetime, timedelta
    records = models.get_records_by_date(date_str)
    summary = {
        'date': date_str,
        'total_records': 0,
        'total_hours': 0.0,
        'total_minutes': 0,
        'quality_breakdown': {'good': 0, 'average': 0, 'poor': 0},
        'classification_breakdown': {'early': 0, 'late': 0},
        'type_breakdown': {'night': 0, 'nap': 0, 'segment': 0},
        'problem_frequency': {},
        'records': [],
    }
    if not records:
        return summary

    total_minutes = 0
    problem_counter = {}
    for r in records:
        sleep_dt = datetime.fromisoformat(r['sleep_time'])
        wake_dt = datetime.fromisoformat(r['wake_time'])
        if wake_dt <= sleep_dt:
            wake_dt += timedelta(days=1)
        duration_minutes = int((wake_dt - sleep_dt).total_seconds() / 60)
        total_minutes += duration_minutes

        quality = r.get('sleep_quality')
        if quality in summary['quality_breakdown']:
            summary['quality_breakdown'][quality] += 1
        classification = r.get('classification')
        if classification in summary['classification_breakdown']:
            summary['classification_breakdown'][classification] += 1
        record_type = r.get('record_type', 'night')
        if record_type in summary['type_breakdown']:
            summary['type_breakdown'][record_type] += 1

        for p in r.get('sleep_problems') or []:
            problem_counter[p] = problem_counter.get(p, 0) + 1

        summary['records'].append({
            'type': record_type,
            'sleep_time': r['sleep_time'],
            'wake_time': r['wake_time'],
            'hours': round(duration_minutes / 60.0, 2),
            'minutes': duration_minutes,
            'quality': quality,
            'classification': classification,
            'problems': r.get('sleep_problems') or [],
        })

    summary['total_records'] = len(records)
    summary['total_minutes'] = total_minutes
    summary['total_hours'] = round(total_minutes / 60.0, 2)
    summary['problem_frequency'] = problem_counter
    return summary


def _format_combined_daily_report(sleep_summary, ai_brief_text):
    """Format a human-readable combined report from sleep summary + AI brief."""
    lines = [f'# {sleep_summary["date"]} 每日综合报告', '']
    lines.append('## 🌙 睡眠摘要')
    lines.append(f'- 总睡眠：{sleep_summary["total_hours"]}h（{sleep_summary["total_records"]} 条记录）')
    q = sleep_summary['quality_breakdown']
    lines.append(f'- 睡眠质量：良好 {q["good"]} / 一般 {q["average"]} / 较差 {q["poor"]}')
    c = sleep_summary['classification_breakdown']
    lines.append(f'- 入睡分类：早睡 {c["early"]} / 晚睡 {c["late"]}')
    if sleep_summary.get('problem_frequency'):
        problem_names = {
            'insomnia': '失眠', 'dreams': '多梦', 'sweats': '多汗',
            'waking': '频醒', 'early_waking': '早醒'
        }
        probs = ' / '.join(
            f'{problem_names.get(k, k)} {v} 次'
            for k, v in sleep_summary['problem_frequency'].items()
        )
        lines.append(f'- 睡眠问题：{probs}')
    lines.append('')
    lines.append('## 🤖 AI 分析结论')
    lines.append(ai_brief_text)
    return '\n'.join(lines)


# ──────────────────────────────────────────────
#  Analysis Reports (period-aware: daily / weekly / monthly)
# ──────────────────────────────────────────────


def _period_bounds(period, anchor_iso):
    """Return (start, end, n_days) for the given period around the anchor date.

    - daily:   start == end == anchor
    - weekly:  start = Monday of anchor's week, end = Sunday of same week
    - monthly: start = first of anchor's month, end = last day of same month
    """
    from datetime import date as _d, timedelta as _td
    try:
        anchor = _d.fromisoformat(anchor_iso)
    except (ValueError, TypeError):
        anchor = _d.today()
    if period == 'daily':
        return anchor.isoformat(), anchor.isoformat(), 1
    if period == 'weekly':
        # ISO weekday: Monday=1 … Sunday=7
        start = anchor - _td(days=anchor.weekday() - 1)
        end = start + _td(days=6)
        return start.isoformat(), end.isoformat(), 7
    if period == 'monthly':
        start = anchor.replace(day=1)
        # First day of next month minus one day
        if start.month == 12:
            next_first = start.replace(year=start.year + 1, month=1)
        else:
            next_first = start.replace(month=start.month + 1)
        end = next_first - _td(days=1)
        return start.isoformat(), end.isoformat(), (end - start).days + 1
    raise ValueError(f'period must be daily/weekly/monthly, got {period!r}')


def _aggregate_meals(from_date, to_date):
    """Aggregate meal_records over [from_date, to_date] inclusive."""
    all_meals = []
    for r in models.get_all_records.__module__:  # noqa — placeholder
        pass
    # Simpler: just call models.get_all_records(from=..., to=...) doesn't exist
    # for meals; use the per-date helper in a loop is wasteful. Use a direct
    # query instead.
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM meal_records WHERE meal_date >= ? AND meal_date <= ? "
        "ORDER BY meal_date ASC, meal_time ASC",
        (from_date, to_date),
    ).fetchall()
    meals = []
    for r in rows:
        d = dict(r)
        if d.get('items_json'):
            try:
                d['items'] = json.loads(d['items_json'])
            except (ValueError, TypeError):
                d['items'] = []
        meals.append(d)
    return meals


def _aggregate_sleep(from_date, to_date):
    """Run the existing reports.py pipeline over [from_date, to_date]."""
    from datetime import date as _d
    from reports import generate_report
    span = (_d.fromisoformat(to_date) - _d.fromisoformat(from_date)).days + 1
    period = 'monthly' if span > 7 else 'weekly'
    return generate_report(period=period, from_date=from_date)


@app.route('/api/reports/<period>/<date>', methods=['GET'])
def get_report_by_period(period, date):
    """Return a saved report by (period, date)."""
    if period not in ('daily', 'weekly', 'monthly'):
        return jsonify({'error': 'period must be daily/weekly/monthly'}), 400
    try:
        from datetime import date as _d
        _d.fromisoformat(date)
    except ValueError:
        return jsonify({'error': 'date 参数格式应为 YYYY-MM-DD'}), 400
    report = daily_report_models.get_report(period, date)
    if not report:
        return jsonify({'period': period, 'date': date, 'report': None}), 404
    return jsonify({'period': period, 'date': date, 'report': report})


@app.route('/api/reports/<period>/dates', methods=['GET'])
def list_report_dates(period):
    """List saved dates for a given period (newest first)."""
    if period not in ('daily', 'weekly', 'monthly'):
        return jsonify({'error': 'period must be daily/weekly/monthly'}), 400
    limit = request.args.get('limit', 365, type=int)
    offset = request.args.get('offset', 0, type=int)
    dates = daily_report_models.list_report_dates(period=period, limit=limit, offset=offset)
    return jsonify({'period': period, 'dates': dates})


def _build_weekly_aggregates(from_date, to_date):
    """Build human-readable aggregate strings for the AI prompt."""
    # Diet
    meals = _aggregate_meals(from_date, to_date)
    if meals:
        meal_summary = nutrition.summarize(meals)
        diet = (
            f"共 {meal_summary['meal_count']} 餐，总热量约 {round(meal_summary['kcal'])} kcal；"
            f"蛋白 {meal_summary['protein_g']}g / 脂肪 {meal_summary['fat_g']}g / 碳水 {meal_summary['carbs_g']}g"
            + (f"；平均健康分 {meal_summary['avg_score']}/10" if meal_summary.get('avg_score') is not None else "")
        )
    else:
        diet = '（本周/本月无饮食记录）'

    # Sleep: re-use the structured pipeline
    sleep_block = _aggregate_sleep(from_date, to_date)
    # sleep_block is the full generate_report dict — we only want the high-
    # level stats in the prompt. Extract a compact summary.
    sleep_summary_text = _summarize_sleep_report(sleep_block)

    # Body metrics: aggregate weight / water / steps from sleep_records (these
    # live on the night record).
    conn = get_connection()
    rows = conn.execute(
        "SELECT weight, water_cups, steps FROM sleep_records "
        "WHERE record_date >= ? AND record_date <= ?",
        (from_date, to_date),
    ).fetchall()
    weights = [r['weight'] for r in rows if r['weight'] is not None]
    waters = [r['water_cups'] for r in rows if r['water_cups'] is not None]
    steps = [r['steps'] for r in rows if r['steps'] is not None]
    metrics = []
    if weights:
        metrics.append(f"体重 {len(weights)} 天记录，均值 {sum(weights)/len(weights):.1f} kg（区间 {min(weights):.1f}–{max(weights):.1f}）")
    if waters:
        avg_cup = sum(waters)/len(waters)
        metrics.append(f"饮水 {len(waters)} 天记录，日均 {avg_cup:.1f} 杯")
    if steps:
        avg_step = sum(steps)/len(steps)
        metrics.append(f"步数 {len(steps)} 天记录，日均 {avg_step:.0f}")
    metrics_text = '；'.join(metrics) or '（本周/本月无身体指标）'

    return {'diet': diet, 'sleep': sleep_summary_text, 'metrics': metrics_text}


def _summarize_sleep_report(rep):
    """Pull the headline numbers from a reports.py output dict."""
    if not isinstance(rep, dict):
        return '（睡眠报告生成失败）'
    total_days = rep.get('total_days_recorded')
    avg_hours = rep.get('avg_sleep_hours')
    parts = []
    if total_days:
        parts.append(f"记录 {total_days} 天")
    if avg_hours is not None:
        parts.append(f"平均时长 {avg_hours}h")
    qb = rep.get('quality_breakdown') or {}
    if qb:
        parts.append(f"质量 良好 {qb.get('good', 0)} / 一般 {qb.get('average', 0)} / 较差 {qb.get('poor', 0)}")
    cb = rep.get('classification_breakdown') or {}
    if cb:
        parts.append(f"入睡 早 {cb.get('early', 0)} / 晚 {cb.get('late', 0)}")
    if not parts:
        return '（本周/本月无睡眠记录）'
    return '；'.join(parts)


@app.route('/api/reports/<period>/generate', methods=['POST'])
def generate_report_by_period(period):
    """Generate and persist a report for the given period.

    For `daily`: existing logic — sleep summary for the date + AI cross-day
    brief (yesterday diet + this morning metrics + sleep subjective feedback).

    For `weekly` / `monthly`: aggregate diet / sleep / body metrics over the
    period, then ask the LLM for a period summary.
    """
    from datetime import date as _d, timedelta as _td

    if period not in ('daily', 'weekly', 'monthly'):
        return jsonify({'error': 'period must be daily/weekly/monthly'}), 400

    date = request.args.get('date') or _today_local()
    try:
        d0 = _d.fromisoformat(date)
    except ValueError:
        return jsonify({'error': 'date 参数格式应为 YYYY-MM-DD'}), 400

    try:
        period_start, period_end, n_days = _period_bounds(period, date)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    if period == 'daily':
        return _generate_daily_report_for(d0)
    return _generate_periodic_report(period, period_start, period_end)


def _generate_daily_report_for(d0):
    """Daily report — sleep summary for `d0` + AI cross-day brief for `d0-1`."""
    from datetime import timedelta as _td
    date = d0.isoformat()
    yesterday = (d0 - _td(days=1)).isoformat()

    try:
        sleep_summary = _compute_daily_sleep_summary(date)
    except Exception as e:
        return jsonify({'error': f'读取睡眠记录失败：{e}'}), 500

    try:
        meals = meal_models.get_all_meals(date=yesterday)
    except Exception as e:
        return jsonify({'error': f'读取饮食记录失败：{e}'}), 500

    meal_summary = nutrition.summarize(meals)
    morning = _extract_morning(date)
    trends = _compute_7d_trends(date)
    profile = _profile_defaults()

    try:
        result = nutrition.daily_brief(
            yesterday, date, meal_summary, morning,
            trends=trends, profile=profile,
            medication=_medication_context(date),
            dream_journal=morning.get('dream_journal'),
            sleep_problems=morning.get('sleep_problems'),
        )
    except Exception as e:
        return jsonify({'error': f'生成 AI 简报失败：{e}'}), 500

    if not result.get('ok'):
        return jsonify({'error': result.get('error', '生成失败')}), 502

    ai_brief_text = result['data']['brief']
    combined_text = _format_combined_daily_report(sleep_summary, ai_brief_text)

    # Preserve any existing chat history when re-generating.
    existing = daily_report_models.get_report('daily', date)
    chat = (existing or {}).get('chat') or []

    try:
        report = daily_report_models.save_report(
            'daily', date, sleep_summary, ai_brief_text,
            combined_text=combined_text, chat=chat,
        )
    except Exception as e:
        return jsonify({'error': f'保存报告失败：{e}'}), 500

    return jsonify({'period': 'daily', 'date': date, 'report': report})


def _generate_periodic_report(period, period_start, period_end):
    """Weekly / monthly report — aggregate + LLM summary."""
    aggregates = _build_weekly_aggregates(period_start, period_end)
    trends = None  # could plug in cross-period trend comparison here
    profile = _profile_defaults()

    try:
        result = nutrition.weekly_brief(
            period_start, period_end,
            weekly_aggregates=aggregates,
            trends=trends,
            profile=profile,
        )
    except Exception as e:
        return jsonify({'error': f'生成 {period} 简报失败：{e}'}), 500

    if not result.get('ok'):
        return jsonify({'error': result.get('error', '生成失败')}), 502

    ai_brief_text = result['data']['brief']

    # sleep_summary field stores the aggregate blocks (so they survive across
    # re-renders). combined_text is the full markdown with header + summary.
    sleep_summary_blob = aggregates
    combined_text = (
        f'# {period_start} ~ {period_end} '
        f'{"月度" if period == "monthly" else "周度"}综合报告\n\n'
        f'## 📊 数据概览\n{aggregates["diet"]}\n{aggregates["metrics"]}\n{aggregates["sleep"]}\n\n'
        f'## 🤖 AI 简报\n\n{ai_brief_text}'
    )

    try:
        report = daily_report_models.save_report(
            period, period_start, sleep_summary_blob, ai_brief_text,
            combined_text=combined_text, chat=[],
        )
    except Exception as e:
        return jsonify({'error': f'保存报告失败：{e}'}), 500

    return jsonify({'period': period, 'date': period_start, 'report': report})


@app.route('/api/reports/daily/<date>/chat', methods=['POST'])
def chat_in_daily_report(date):
    """Append a user message + AI reply to the daily report's chat history.

    Persists both turns in `daily_reports.chat_json` so the conversation is
    preserved as part of the saved report and viewable later.
    """
    from datetime import date as _d
    try:
        _d.fromisoformat(date)
    except ValueError:
        return jsonify({'error': 'date 参数格式应为 YYYY-MM-DD'}), 400

    data = request.get_json(silent=True) or {}
    user_message = (data.get('message') or '').strip()
    if not user_message:
        return jsonify({'error': 'message 不能为空'}), 400

    # Persist the user turn first so even a downstream LLM failure keeps history.
    daily_report_models.append_chat_message('daily', date, 'user', user_message)

    # Reuse the existing /api/daily-brief/chat LLM pipeline by re-implementing
    # the call here (so the route works even if that endpoint is later removed).
    yesterday = (_d.fromisoformat(date) - __import__('datetime').timedelta(days=1)).isoformat()
    meals = meal_models.get_all_meals(date=yesterday)
    meal_summary = nutrition.summarize(meals)
    morning = _extract_morning(date)
    trends = _compute_7d_trends(date)
    profile = _profile_defaults()
    existing = daily_report_models.get_report('daily', date)
    previous_brief = (existing or {}).get('ai_brief_text') or ''
    history = ((existing or {}).get('chat') or [])[:-1]  # exclude the just-appended user turn

    try:
        result = nutrition.chat_brief(
            yesterday, date, meal_summary, morning,
            previous_brief, user_message,
            history=history,
            trends=trends, profile=profile,
            medication=_medication_context(date),
            dream_journal=morning.get('dream_journal'),
            sleep_problems=morning.get('sleep_problems'),
        )
    except Exception as e:
        return jsonify({'error': f'AI 回复失败：{e}'}), 502

    if not result.get('ok'):
        return jsonify({'error': result.get('error', '回复失败')}), 502

    # chat_brief returns the same ok-shape as daily_brief: data.brief holds
    # the assistant text (not data.reply).
    reply_text = (result.get('data') or {}).get('brief') or ''
    if not reply_text.strip():
        return jsonify({'error': 'AI 未返回有效回复，请重试'}), 502

    daily_report_models.append_chat_message('daily', date, 'assistant', reply_text)
    return jsonify(daily_report_models.get_report('daily', date))


@app.route('/api/reports/daily/<date>/chat', methods=['GET'])
def get_daily_chat_history(date):
    """Return the persisted chat history for a daily report (so the UI can
    restore a previous conversation on refresh or date jump)."""
    from datetime import date as _d
    try:
        _d.fromisoformat(date)
    except ValueError:
        return jsonify({'error': 'date 参数格式应为 YYYY-MM-DD'}), 400
    report = daily_report_models.get_report('daily', date)
    if not report:
        return jsonify({'date': date, 'chat': []})
    return jsonify({'date': date, 'chat': report.get('chat') or []})


# ──────────────────────────────────────────────
#  Period / Menstrual Cycle Tracking
# ──────────────────────────────────────────────


@app.route('/api/periods', methods=['GET'])
def list_periods():
    """List period records, optionally filtered by date range or specific date."""
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    date = request.args.get('date')
    periods = period_models.get_all_periods(from_date=from_date, to_date=to_date, date=date)
    return jsonify(periods)


@app.route('/api/periods/summary', methods=['GET'])
def period_cycle_summary():
    """Return cycle statistics + predictions (next period, ovulation, current phase)."""
    summary = period_models.get_cycle_summary()
    return jsonify(summary)


@app.route('/api/periods/<int:period_id>', methods=['GET'])
def get_period(period_id):
    """Get a single period record by ID."""
    period = period_models.get_period_by_id(period_id)
    if period is None:
        return jsonify({'error': 'Period record not found'}), 404
    return jsonify(period)


@app.route('/api/periods', methods=['POST'])
def create_period():
    """Create a new period record."""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body must be JSON'}), 400

    errors = _validate_period_data(data)
    if errors:
        return jsonify({'error': errors[0]}), 400

    period = period_models.create_period(data)
    return _created(period, '经期记录')


@app.route('/api/periods/<int:period_id>', methods=['PUT'])
def update_period(period_id):
    """Update an existing period record by ID."""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body must be JSON'}), 400

    errors = _validate_period_data(data, partial=True)
    if errors:
        return jsonify({'error': errors[0]}), 400

    period = period_models.update_period_by_id(period_id, data)
    if period is None:
        return jsonify({'error': 'Period record not found'}), 404
    return jsonify(period)


@app.route('/api/periods/<int:period_id>', methods=['DELETE'])
def delete_period(period_id):
    """Delete a period record by ID."""
    deleted = period_models.delete_period_by_id(period_id)
    if not deleted:
        return jsonify({'error': 'Period record not found'}), 404
    return '', 204


def _validate_period_data(data, partial=False):
    """Validate period record input. Returns a list of error strings (empty = ok)."""
    errors = []
    if not partial or 'record_date' in data:
        if not data.get('record_date'):
            errors.append('请选择日期。')
    if 'flow' in data and data['flow'] not in ('none', 'light', 'normal', 'heavy'):
        errors.append('流量取值无效。')
    return errors


# ──────────────────────────────────────────────
#  Medication Tracking
# ──────────────────────────────────────────────


# Allowed values mirror the remaining CHECK constraints declared in database.py.
_MED_DOSAGE_UNITS = {'粒', '支', '片', 'ml', 'mg', '滴', '袋', '颗'}
_MED_SLOTS         = {'morning', 'noon', 'evening', 'night'}

# 类别不再是硬编码枚举 —— 真源是 medication_categories 表，
# 用户可在「强化健康」页自助添加（如感冒药、肠胃药）。
def _med_category_keys():
    try:
        return set(medication_models.get_medication_category_keys())
    except Exception:
        return {'supplement', 'antidepressant', 'other'}


def _med_category_labels():
    try:
        disp = medication_models.get_category_display_map()
        return {k: f"{v['emoji']} {v['label']}" for k, v in disp.items()}
    except Exception:
        return {'supplement': '🍃 保健类',
                'antidepressant': '💊 抗抑郁药',
                'other': '📦 其他'}

# Slot labels (Chinese) used by the dashboard summary card.
_MED_SLOT_LABELS = {
    'morning': '早上',
    'noon':    '中午',
    'evening': '晚上',
    'night':   '睡前',
}


def _validate_medication_data(data, partial=False):
    """Validate medication record input. Returns a list of error strings."""
    errors = []

    if not partial or 'record_date' in data:
        if not data.get('record_date'):
            errors.append('请选择日期。')
    if 'dosage_unit' in data and data['dosage_unit'] not in _MED_DOSAGE_UNITS:
        errors.append(f'剂量单位必须是：{"/".join(sorted(_MED_DOSAGE_UNITS))}')
    if 'category' in data and data['category'] not in _med_category_keys():
        errors.append('类别取值无效，请从下拉里选择（可点「+ 新类别」添加）。')
    if 'administration_slot' in data and data['administration_slot'] not in _MED_SLOTS:
        errors.append('时段取值无效。')

    # Always required for create; for partial update skip unless provided.
    if not partial:
        if not (data.get('medication_name') or '').strip():
            errors.append('请填写药名/补剂名。')
        if 'dosage' in data and data['dosage'] is not None and data['dosage'] != '':
            try:
                d = float(data['dosage'])
                if d <= 0 or d > 1000:
                    errors.append('剂量必须在 0–1000 之间。')
            except (ValueError, TypeError):
                errors.append('剂量必须是数字。')

    return errors


@app.route('/api/medications', methods=['GET'])
def list_medications():
    """List medication records, optionally filtered by date range or one date."""
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    date = request.args.get('date')
    records = medication_models.get_all_medications(
        from_date=from_date, to_date=to_date, date=date
    )
    return jsonify(records)


@app.route('/api/medications/summary', methods=['GET'])
def medication_summary():
    """Aggregate today's medication log for the dashboard.

    Returns the roll-up produced by medication_models.get_daily_medication_summary().
    Missing date → empty summary (counts are 0, by_slot lists are empty).
    """
    from datetime import date as _date_cls
    date_str = (request.args.get('date') or _date_cls.today().isoformat()).strip()
    try:
        _date_cls.fromisoformat(date_str)
    except ValueError:
        return jsonify({'error': 'date 参数格式应为 YYYY-MM-DD'}), 400
    return jsonify({'date': date_str,
                    'summary': medication_models.get_daily_medication_summary(date_str),
                    'category_labels': _med_category_labels(),
                    'slot_labels': _MED_SLOT_LABELS})


@app.route('/api/medication-categories', methods=['GET'])
def list_medication_categories():
    """Return every medication category (key / label / emoji / color)."""
    return jsonify(medication_models.get_medication_categories())


@app.route('/api/medication-categories', methods=['POST'])
def create_medication_category():
    """Add a user-defined medication category.

    Body: {"label": "感冒药", "emoji": "🤧"}
    Idempotent: posting an existing label returns 200 with the existing row.
    """
    data = request.get_json(silent=True) or {}
    label = (data.get('label') or '').strip()
    emoji = (data.get('emoji') or '📦').strip() or '📦'
    if not label:
        return jsonify({'error': '类别名称不能为空'}), 400
    try:
        category, created = medication_models.add_medication_category(label, emoji)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if category is None:
        return jsonify({'error': '类别写入后未能确认保存，请重试'}), 500
    return jsonify(category), (201 if created else 200)


@app.route('/api/medication-categories/<int:cat_id>', methods=['DELETE'])
def delete_medication_category(cat_id):
    """Delete a user-added category (built-ins and in-use ones are refused)."""
    ok, err = medication_models.delete_medication_category(cat_id)
    if not ok:
        return jsonify({'error': err}), 400
    return '', 204


def _validate_quick_med_data(data, partial=False):
    """Validate a 常用药 (quick_meds) payload. Returns a list of error strings."""
    errors = []
    if not partial or 'medication_name' in data:
        if not (data.get('medication_name') or '').strip():
            errors.append('请填写药名/补剂名。')
    if 'dosage_unit' in data and data['dosage_unit'] not in _MED_DOSAGE_UNITS:
        errors.append(f'剂量单位必须是：{"/".join(sorted(_MED_DOSAGE_UNITS))}')
    if 'category' in data and data['category'] not in _med_category_keys():
        errors.append('类别取值无效，请从下拉里选择（可点「+ 新类别」添加）。')
    if 'administration_slot' in data and data['administration_slot'] not in _MED_SLOTS:
        errors.append('时段取值无效。')
    if 'dosage' in data:
        try:
            d = float(data['dosage'])
            if d <= 0 or d > 1000:
                errors.append('剂量必须在 0–1000 之间。')
        except (ValueError, TypeError):
            errors.append('剂量必须是数字。')
    return errors


@app.route('/api/quick-meds', methods=['GET'])
def list_quick_meds():
    """常用药（一键打卡按钮的真源）。改剂量就是改这里的记录。"""
    return jsonify(quick_med_models.list_quick_meds())


@app.route('/api/quick-meds', methods=['POST'])
def create_quick_med():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({'error': 'Request body must be JSON'}), 400
    errors = _validate_quick_med_data(data)
    if errors:
        return jsonify({'error': errors[0]}), 400
    try:
        record = quick_med_models.create_quick_med(data)
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    return _created(record, '常用药')


@app.route('/api/quick-meds/<int:qid>', methods=['PUT'])
def update_quick_med(qid):
    data = request.get_json(silent=True)
    if not data:
        return jsonify({'error': 'Request body must be JSON'}), 400
    errors = _validate_quick_med_data(data, partial=True)
    if errors:
        return jsonify({'error': errors[0]}), 400
    try:
        record = quick_med_models.update_quick_med_by_id(qid, data)
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    if record is None:
        return jsonify({'error': '常用药不存在'}), 404
    return jsonify(record)


@app.route('/api/quick-meds/<int:qid>', methods=['DELETE'])
def delete_quick_med(qid):
    if not quick_med_models.delete_quick_med_by_id(qid):
        return jsonify({'error': '常用药不存在'}), 404
    return '', 204


@app.route('/api/medications/<int:med_id>', methods=['GET'])
def get_medication(med_id):
    """Get a single medication record by ID."""
    record = medication_models.get_medication_by_id(med_id)
    if record is None:
        return jsonify({'error': 'Medication record not found'}), 404
    return jsonify(record)


@app.route('/api/medications', methods=['POST'])
def create_medication():
    """Create a new medication record."""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body must be JSON'}), 400

    errors = _validate_medication_data(data)
    if errors:
        return jsonify({'error': errors[0]}), 400

    record = medication_models.create_medication(data)
    return _created(record, '用药记录')


@app.route('/api/medications/<int:med_id>', methods=['PUT'])
def update_medication(med_id):
    """Update an existing medication record by ID."""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body must be JSON'}), 400

    errors = _validate_medication_data(data, partial=True)
    if errors:
        return jsonify({'error': errors[0]}), 400

    record = medication_models.update_medication_by_id(med_id, data)
    if record is None:
        return jsonify({'error': 'Medication record not found'}), 404
    return jsonify(record)


@app.route('/api/medications/<int:med_id>', methods=['DELETE'])
def delete_medication(med_id):
    """Delete a medication record by ID."""
    deleted = medication_models.delete_medication_by_id(med_id)
    if not deleted:
        return jsonify({'error': 'Medication record not found'}), 404
    return '', 204


@app.route('/api/medication-correlation', methods=['GET'])
def medication_correlation_route():
    """Medication × health correlation across a window.

    Groups Whoop recovery / RHR / HRV and sleep hours around the first
    medication day ("before" vs "after") and by daily adherence
    ("complete" vs "incomplete"). Optional query params:
        ?from=YYYY-MM-DD   window start (default: 13 days before first pill)
        ?to=YYYY-MM-DD     window end   (default: today)
    """
    from_date = request.args.get('from') or None
    to_date = request.args.get('to') or None

    def _valid(ds):
        try:
            from datetime import date as _d
            _d.fromisoformat(ds)
            return True
        except (TypeError, ValueError):
            return False

    if from_date and not _valid(from_date):
        return jsonify({'error': 'from 参数格式应为 YYYY-MM-DD'}), 400
    if to_date and not _valid(to_date):
        return jsonify({'error': 'to 参数格式应为 YYYY-MM-DD'}), 400

    try:
        from models.health import medication_correlation
        result = medication_correlation(from_date=from_date, to_date=to_date)
    except Exception as e:
        return jsonify({'error': f'关联分析失败：{e}'}), 500
    return jsonify(result)


# ──────────────────────────────────────────────
#  Workout Check-ins (dance classes etc.)
# ──────────────────────────────────────────────

from models import workout as workout_models

_WORKOUT_TYPES = set(workout_models.WORKOUT_TYPES)
_WORKOUT_INTENSITIES = set(workout_models.INTENSITIES)


def _validate_workout_data(data, partial=False):
    """Validate workout check-in input. Returns a list of error strings."""
    errors = []
    if not partial or 'workout_date' in data:
        wd = (data.get('workout_date') or '').strip()
        if not wd:
            errors.append('请选择日期。')
        else:
            try:
                from datetime import date as _d
                _d.fromisoformat(wd)
            except ValueError:
                errors.append('日期格式应为 YYYY-MM-DD。')
    if 'workout_type' in data and data['workout_type'] not in _WORKOUT_TYPES:
        errors.append('运动类型取值无效。')
    if 'intensity' in data and data['intensity'] not in _WORKOUT_INTENSITIES:
        errors.append('强度取值无效。')
    if 'duration_min' in data and data['duration_min'] is not None and data['duration_min'] != '':
        try:
            d = int(data['duration_min'])
            if d < 5 or d > 600:
                errors.append('时长必须在 5–600 分钟之间。')
        except (ValueError, TypeError):
            errors.append('时长必须是整数分钟。')
    return errors


@app.route('/api/workouts', methods=['GET'])
def list_workouts():
    """List workout check-ins (?date= / ?from=&to=). Each row carries the
    same-day Whoop sessions under `whoop` for strain/HR display."""
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    date = request.args.get('date')
    records = workout_models.get_all_workouts(from_date=from_date, to_date=to_date, date=date)
    # 同一天可能既有手动打卡又有 Whoop 自动捕获的 session——一次查询按日期
    # 分组挂到每条打卡上，避免 N+1（列表接口严禁循环内逐条查远程库）。
    if records:
        lo = min(r['workout_date'] for r in records)
        hi = max(r['workout_date'] for r in records)
        conn = workout_models.get_connection()
        whoop_by_date = {}
        for w in conn.execute(
            "SELECT record_date, sport_name, strain, avg_heart_rate, max_heart_rate,"
            "       kilojoule, start_time, end_time FROM whoop_workouts"
            " WHERE record_date >= ? AND record_date <= ? ORDER BY start_time",
            (lo, hi),
        ).fetchall():
            whoop_by_date.setdefault(w['record_date'], []).append(dict(w))
        conn.close()
        for r in records:
            r['whoop'] = whoop_by_date.get(r['workout_date'], [])
    return jsonify(records)


@app.route('/api/workouts/summary', methods=['GET'])
def workout_summary():
    """Aggregate check-ins for the dashboard / hero strip (?days=30&date=)."""
    from datetime import date as _date_cls
    try:
        days = int(request.args.get('days', 30))
        days = max(1, min(days, 365))
    except ValueError:
        days = 30
    anchor = (request.args.get('date') or _date_cls.today().isoformat()).strip()
    try:
        _date_cls.fromisoformat(anchor)
    except ValueError:
        return jsonify({'error': 'date 参数格式应为 YYYY-MM-DD'}), 400
    return jsonify(workout_models.get_workout_summary(days=days, anchor=anchor))


@app.route('/api/workouts/<int:wid>', methods=['GET'])
def get_workout(wid):
    record = workout_models.get_workout_by_id(wid)
    if record is None:
        return jsonify({'error': 'Workout record not found'}), 404
    return jsonify(record)


@app.route('/api/workouts', methods=['POST'])
def create_workout():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body must be JSON'}), 400
    errors = _validate_workout_data(data)
    if errors:
        return jsonify({'error': errors[0]}), 400
    record = workout_models.create_workout(data)
    return _created(record, '运动打卡')


@app.route('/api/workouts/<int:wid>', methods=['PUT'])
def update_workout(wid):
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body must be JSON'}), 400
    errors = _validate_workout_data(data, partial=True)
    if errors:
        return jsonify({'error': errors[0]}), 400
    record = workout_models.update_workout_by_id(wid, data)
    if record is None:
        return jsonify({'error': 'Workout record not found'}), 404
    return jsonify(record)


@app.route('/api/workouts/<int:wid>', methods=['DELETE'])
def delete_workout(wid):
    deleted = workout_models.delete_workout_by_id(wid)
    if not deleted:
        return jsonify({'error': 'Workout record not found'}), 404
    return '', 204


@app.route('/api/workout-correlation', methods=['GET'])
def workout_correlation_route():
    """Workout-day vs rest-day correlation (?from= ?to=, default last 30 days).

    Evening dance class effect lands on the same night's sleep, which this app
    files under the wake date — so pairing shifts +1 day. Rule-based reading.
    """
    from_date = request.args.get('from') or None
    to_date = request.args.get('to') or None

    def _valid(ds):
        try:
            from datetime import date as _d
            _d.fromisoformat(ds)
            return True
        except (TypeError, ValueError):
            return False

    if from_date and not _valid(from_date):
        return jsonify({'error': 'from 参数格式应为 YYYY-MM-DD'}), 400
    if to_date and not _valid(to_date):
        return jsonify({'error': 'to 参数格式应为 YYYY-MM-DD'}), 400

    try:
        from models.health import workout_correlation
        result = workout_correlation(from_date=from_date, to_date=to_date)
    except Exception as e:
        return jsonify({'error': f'关联分析失败：{e}'}), 500
    return jsonify(result)


# ──────────────────────────────────────────────
#  Whoop Integration (OAuth + Sync)
# ──────────────────────────────────────────────


@app.route('/api/whoop/auth')
def whoop_auth():
    """Redirect to Whoop OAuth authorization page."""
    from whoop.client import WhoopClient
    client = WhoopClient()
    if not client.client_id:
        return jsonify({'error': 'Whoop API not configured. Set WHOOP_CLIENT_ID and WHOOP_CLIENT_SECRET in .env'}), 400
    auth_url = client.get_authorization_url()
    return jsonify({'auth_url': auth_url})


@app.route('/api/whoop/callback')
def whoop_callback():
    """OAuth callback — exchange code for tokens."""
    code = request.args.get('code')
    state = request.args.get('state')
    error = request.args.get('error')
    if error:
        return jsonify({'error': f'Whoop authorization denied: {error}'}), 400
    if not code:
        return jsonify({'error': 'No authorization code provided'}), 400

    from whoop.client import WhoopClient
    client = WhoopClient()
    try:
        client.exchange_code(code, state=state)
        _invalidate_whoop_status_cache()  # 连接状态已翻转，丢掉旧缓存
        # Redirect back to main app — JS will detect connected status
        return redirect('/?whoop=connected')
    except Exception as e:
        # On error, still redirect to main app with error message
        error_msg = urllib.parse.quote(str(e))
        return redirect(f'/?whoop=error&msg={error_msg}')


# Whoop 连接状态进程内短缓存。状态读的是 Turso 云库（每次 2 次东京往返：
# SELECT 1 探活 + token 查询），而连接状态本身极少变化——60s 内复用结果，
# 让同步 Tab 的「检查中...」不再每次付网络往返。授权回调/断开时主动失效。
_whoop_status_cache = {"at": 0.0, "result": None}
_WHOOP_STATUS_TTL_SECONDS = 60


def _invalidate_whoop_status_cache():
    _whoop_status_cache["at"] = 0.0
    _whoop_status_cache["result"] = None


@app.route('/api/whoop/status')
def whoop_status():
    """Check Whoop connection status."""
    now = time.time()
    cached = _whoop_status_cache["result"]
    if cached is not None and (now - _whoop_status_cache["at"]) < _WHOOP_STATUS_TTL_SECONDS:
        return jsonify(dict(cached))
    try:
        from whoop.client import WhoopClient
        client = WhoopClient()
        authenticated = client.is_authenticated()
    except Exception as e:
        # DB (Turso) hiccup should not be reported as "not connected"
        # 注意：失败结果不写缓存，下次请求立即重试。
        return jsonify({'authenticated': False, 'db_error': True, 'error': str(e)})
    result = {'authenticated': authenticated}
    if authenticated:
        # Show masked client ID for reference
        result['client_id'] = client.client_id[:8] + '...'
    _whoop_status_cache["at"] = now
    _whoop_status_cache["result"] = dict(result)
    return jsonify(result)


def _get_meta(key, default=None):
    """Read a key from the _meta table (cross-run state like last sync time)."""
    try:
        conn = get_connection()
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS _meta (key TEXT PRIMARY KEY, value TEXT)")
            cur = conn.execute("SELECT value FROM _meta WHERE key = ?", (key,))
            row = cur.fetchone()
        finally:
            conn.close()
        return row[0] if row else default
    except Exception:
        return default


def _set_meta(key, value):
    """Write a key to the _meta table (best-effort)."""
    try:
        conn = get_connection()
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS _meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                "INSERT OR REPLACE INTO _meta (key, value) VALUES (?, ?)",
                (str(key), str(value)),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _record_sync_time():
    """Stamp the last successful Whoop sync time as Beijing time (+8).

    Use the *UTC* clock: `datetime.now()` is UTC on Render but already +08:00
    on the local Mac, so adding 8h unconditionally produced a timestamp 8
    hours in the future on the local instance.
    """
    from datetime import datetime, timezone, timedelta
    beijing = datetime.now(timezone.utc) + timedelta(hours=8)
    _set_meta("last_whoop_sync", beijing.strftime("%Y-%m-%d %H:%M:%S"))


def _whoop_utc_to_beijing_iso(ts):
    """Convert Whoop's UTC timestamp to an ISO string with +08:00 offset.

    '2026-12-08T23:43:09.775Z' -> '2026-12-09T07:43:09+08:00'
    Keeping the offset lets the browser compute the age reliably.
    """
    from datetime import datetime, timezone, timedelta
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt.astimezone(timezone(timedelta(hours=8))).strftime(
            "%Y-%m-%dT%H:%M:%S+08:00"
        )
    except (ValueError, TypeError):
        return None


def _sync_stats_succeeded(stats):
    """Return True only when a sync actually moved data.

    `sync_all_whoop()` never raises on auth failure — it returns per-source
    dicts like {"error": "Not authenticated with Whoop", "synced": 0} instead.
    Treating such a run as "successful" would keep refreshing last_sync_at and
    make the UI claim "最后同步：<now>" while nothing was ever written — which
    is exactly how a multi-day data gap stayed invisible for 5 days.
    """
    if not isinstance(stats, dict):
        return False
    total = 0
    for key in ("created", "updated", "synced"):
        try:
            total += int(stats.get(key) or 0)
        except (TypeError, ValueError):
            pass
    return total > 0


def _sync_stats_error(stats):
    """Extract the first per-source error message from sync stats, if any."""
    if not isinstance(stats, dict):
        return None
    for source in ("sleep", "daily", "workouts"):
        err = (stats.get(source) or {}).get("error")
        if err:
            return str(err)
    return None


def _whoop_authenticated():
    """Best-effort Whoop connection check that never raises.

    Returned by /api/sync-health so the frontend can trust the backend's
    authoritative state instead of scraping its own status text from the DOM.
    """
    try:
        from whoop.client import WhoopClient
        return bool(WhoopClient().is_authenticated())
    except Exception:
        return False


def _stamp_sync_outcome(stats):
    """Record sync outcome: refresh last_sync_at only on real data movement;
    otherwise persist the reason so the UI can surface the failure."""
    try:
        # 云端最新数据时间每次都刷新（哪怕本轮没写入新记录），
        # 它是判断「上游没上传」还是「本应用没同步」的关键依据。
        cloud_utc = stats.get("cloud_latest_at_utc") if isinstance(stats, dict) else None
        if cloud_utc:
            cloud_bj = _whoop_utc_to_beijing_iso(cloud_utc)
            if cloud_bj:
                _set_meta("whoop_cloud_latest", cloud_bj)
    except Exception:
        pass
    try:
        if _sync_stats_succeeded(stats):
            _record_sync_time()
            _set_meta("last_whoop_sync_error", "")
        else:
            err = _sync_stats_error(stats) or "未同步到任何数据（手环无新数据或未连接）"
            _set_meta("last_whoop_sync_error", err)
            print(f"[sync] no data synced: {err}")
    except Exception as e:
        print(f"[sync] failed to stamp outcome: {e}")


# 早上 8 点后今日睡眠仍未到 → 本机桌面通知（仅 macOS 的 launchd 进程）
_MISSING_SLEEP_NOTIFY_HOUR = 8
_MISSING_SLEEP_STALE_HOURS = 3


def _maybe_notify_missing_sleep():
    """Once per day after 08:00, notify if today's sleep is still missing AND
    the Whoop cloud itself has been stale for hours.

    The staleness guard avoids false alarms when the user simply sleeps in:
    in that case the strap keeps uploading HR/cycle data, so the cloud is fresh
    even though no sleep record exists yet. Only a *stale cloud* + missing sleep
    means the strap→phone→cloud upload is actually broken.

    Runs only on macOS (the local launchd service); Render/Linux skips it.
    """
    import platform
    if platform.system() != "Darwin":
        return
    from datetime import datetime, timedelta

    now = datetime.now()
    if now.hour < _MISSING_SLEEP_NOTIFY_HOUR:
        return
    today = now.strftime("%Y-%m-%d")
    if _get_meta("missing_sleep_notify_date") == today:
        return
    try:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM sleep_records WHERE record_date = ?", (today,)
            ).fetchone()
            count = int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return
    if count > 0:
        return

    cloud_iso = _get_meta("whoop_cloud_latest", None)
    stale = True
    if cloud_iso:
        try:
            dt = datetime.fromisoformat(cloud_iso)
            stale = (now.astimezone(dt.tzinfo) - dt) > timedelta(
                hours=_MISSING_SLEEP_STALE_HOURS
            )
        except (ValueError, TypeError):
            stale = True
    if not stale:
        return

    try:
        import subprocess
        if cloud_iso:
            cloud_txt = cloud_iso[5:16].replace("T", " ")
            msg = (
                f"今天（{today}）的睡眠数据还没到，Whoop 云端最后更新于 {cloud_txt}。"
                "请打开 Whoop App 手动同步一次。"
            )
        else:
            msg = f"今天（{today}）的睡眠数据还没到，请打开 Whoop App 手动同步一次。"
        subprocess.run(
            ["osascript", "-e",
             f'display notification {json.dumps(msg, ensure_ascii=False)} '
             f'with title "睡眠数据还没到"'],
            timeout=10, check=False,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        print("[notify] missing-sleep desktop notification sent")
    except Exception as e:
        print(f"[notify] failed: {e}")
    _set_meta("missing_sleep_notify_date", today)


# ── Async Whoop sync (non-blocking) ────────────
# 同步要访问 Whoop 云端 + Turso 云数据库，可能很慢甚至卡住。
# 若在 Web 请求线程里同步执行，会把 waitress 工作线程占满，导致服务器整体无响应。
# 因此改为后台线程执行：Web 请求立即返回，前端轮询 /api/whoop/sync/status 取结果。

_sync_state = {
    "running": False,
    "started_at": None,   # epoch seconds
    "finished_at": None,  # epoch seconds
    "result": None,
    "error": None,
}

# 后台同步任务如果超过这么久仍未结束，就视为卡死/丢失，允许前端重新触发。
_SYNC_JOB_MAX_AGE_SECONDS = 5 * 60


def _is_sync_stale():
    """Return True if a previously-started sync is suspiciously old."""
    if not _sync_state["running"] or not _sync_state["started_at"]:
        return False
    return (time.time() - _sync_state["started_at"]) > _SYNC_JOB_MAX_AGE_SECONDS


def _reset_sync_state():
    """Mark any running sync as finished-with-timeout."""
    _sync_state["running"] = False
    _sync_state["finished_at"] = time.time()
    if _sync_state["error"] is None and _sync_state["result"] is None:
        _sync_state["error"] = {
            "message": "同步任务超时未完成，请检查后端日志或重启服务",
            "need_auth": False,
        }


def _run_sync_job(days_back):
    """Run the Whoop sync in a daemon thread; update _sync_state."""
    global _sync_state
    _sync_state["started_at"] = time.time()
    _sync_state["error"] = None
    _sync_state["result"] = None
    try:
        from whoop.sync import sync_all_whoop
        stats = sync_all_whoop(days_back=days_back)
        _sync_state["result"] = stats
    except PermissionError as e:
        _sync_state["error"] = {"message": str(e), "need_auth": True}
    except Exception as e:
        _sync_state["error"] = {"message": str(e), "need_auth": False}
    else:
        # 只有真正写入/更新了数据才算同步成功；空跑时记录原因，不再刷新
        # last_sync_at（否则前端会一直显示“最后同步：刚刚”，掩盖掉线故障）
        _stamp_sync_outcome(stats)
    finally:
        _sync_state["running"] = False
        _sync_state["finished_at"] = time.time()


@app.route('/api/whoop/sync', methods=['POST'])
def whoop_sync():
    """Trigger a Whoop data sync. Runs in background; poll /api/whoop/sync/status."""
    days_back = request.args.get('days', 30, type=int)
    if _sync_state["running"]:
        if _is_sync_stale():
            _reset_sync_state()
        else:
            return jsonify({"status": "already_running", "started_at": _sync_state["started_at"]})
    _sync_state["running"] = True
    _sync_state["started_at"] = time.time()
    threading.Thread(target=_run_sync_job, args=(days_back,), daemon=True).start()
    return jsonify({"status": "started", "started_at": _sync_state["started_at"]})


@app.route('/api/whoop/sync/status')
def whoop_sync_status():
    """Poll the current/last Whoop sync job state."""
    st = dict(_sync_state)
    if st["started_at"]:
        st["elapsed"] = int(time.time() - st["started_at"])
    return jsonify(st)


@app.route('/api/healthz')
def healthz():
    """Lightweight liveness probe — does NOT touch DB or Whoop.
    Use this to tell 'server alive' from 'server wedged'."""
    return jsonify({"status": "ok", "now": int(time.time())})


@app.route('/api/sync-health')
def sync_health():
    """Report sync health facts: whether a given date's sleep arrived + last sync.

    The 'date' param is supplied by the client in its own local timezone (browser)
    to avoid server/UTC drift. The *decision* of whether a gap is suspected is left
    to the client, which knows the user's real local time — this endpoint only
    returns the raw facts.
    """
    from datetime import datetime, timezone, timedelta
    from database import get_connection
    date = request.args.get('date') or (
        datetime.now(timezone.utc) + timedelta(hours=8)
    ).strftime("%Y-%m-%d")
    try:
        conn = get_connection()
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS _meta (key TEXT PRIMARY KEY, value TEXT)")
            cur = conn.execute(
                "SELECT COUNT(*) AS c FROM sleep_records WHERE record_date = ?", (date,)
            )
            row = cur.fetchone()
            sleep_count = int(row[0]) if row else 0
            cur2 = conn.execute("SELECT COUNT(*) AS c FROM sleep_records")
            row2 = cur2.fetchone()
            total = int(row2[0]) if row2 else 0
            # 最后一条记录的日期 → 前端据此展示“已断档 N 天”。
            # 单日缺失（今天还没睡）属正常，连续多日缺失才值得报警。
            cur3 = conn.execute("SELECT MAX(record_date) AS d FROM sleep_records")
            row3 = cur3.fetchone()
            last_record_date = (row3[0] if row3 else None)
            # 一次性读出 _meta 与 token：到 Turso 每建一次连接都很慢，合并查询
            # 比连续调用 _get_meta()/WhoopClient() 快一个数量级。
            mrows = conn.execute(
                "SELECT key, value FROM _meta WHERE key IN "
                "('last_whoop_sync','last_whoop_sync_error','whoop_cloud_latest','whoop_auth_error')"
            ).fetchall()
            meta = {r[0]: r[1] for r in mrows}
            trow = conn.execute(
                "SELECT access_token FROM whoop_tokens WHERE id = 1"
            ).fetchone()
            has_token = bool(trow and trow[0])
        finally:
            conn.close()
    except Exception as e:
        # DB (Turso) unreachable — report facts we have, flag the DB error
        return jsonify({
            "date": date,
            "sleep_count": 0,
            "has_history": None,
            "last_sync_at": _get_meta("last_whoop_sync", None),
            "last_sync_error": _get_meta("last_whoop_sync_error", None),
            "cloud_latest_at": _get_meta("whoop_cloud_latest", None),
            "authenticated": _whoop_authenticated(),
            "db_error": True,
            "error": str(e),
        })
    # 断档天数：最后一条记录距今几个自然日（今天 8-31、末条 8-26 → 5）
    missing_days = 0
    if last_record_date:
        try:
            from datetime import date as _date_cls
            last_d = _date_cls.fromisoformat(last_record_date[:10])
            today_d = _date_cls.fromisoformat(str(date)[:10])
            missing_days = max(0, (today_d - last_d).days)
        except (ValueError, TypeError):
            missing_days = 0

    return jsonify({
        "date": date,
        "sleep_count": sleep_count,
        "has_history": total > 0,
        "last_record_date": last_record_date,
        "missing_days": missing_days,
        "last_sync_at": meta.get("last_whoop_sync"),
        # 非空 → 上一次同步“跑了但没拿到数据”，前端据此报警而非显示假的成功时间
        "last_sync_error": meta.get("last_whoop_sync_error"),
        # Whoop 云端最后一次有任何数据的时间（ISO +08:00）。用于区分
        # 「云端没数据/手环没上传」和「本应用没同步」。
        "cloud_latest_at": meta.get("whoop_cloud_latest"),
        # 由后端权威判定连接状态，前端不再依赖 DOM 文本猜测
        "authenticated": bool(has_token) and not meta.get("whoop_auth_error"),
    })


@app.route('/api/whoop/daily')
def whoop_daily():
    """Return Whoop daily metrics (recovery + strain/HR) for a date range."""
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    from models.health import get_whoop_daily
    return jsonify(get_whoop_daily(from_date, to_date))


@app.route('/api/whoop/workouts')
def whoop_workouts():
    """Return Whoop workout sessions for a date range."""
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    from models.health import get_workouts
    return jsonify(get_workouts(from_date, to_date))


@app.route('/api/healthkit/ingest', methods=['POST'])
def healthkit_ingest():
    """Receive Apple Health / external metric pushes (e.g. Health Auto Export).

    Accepts several shapes for flexibility:
      Single:  {"date": "2026-08-02", "metric_type": "steps", "value": 12345}
      Batch:   [{"date":"...","metric_type":"steps","value":...}, ...]
      HAExport-style: {"date":"...", "metric_type":"StepCount", "value": 12345}
      Apple-format: {"startDate":"2026-08-02", "type":"StepCount", "value":12345, "unit":"count"}
    Rejects nothing destructive; only inserts/updates health_metrics rows.
    """
    # ── 共享密钥校验：防止局域网 / Tailscale 网内任意设备写入健康数据 ──
    api_key = os.environ.get('HEALTHKIT_API_KEY')
    if api_key:
        provided = request.args.get('key') or request.headers.get('X-Api-Key')
        if provided != api_key:
            return jsonify({'error': 'Unauthorized: missing or invalid API key'}), 401
    else:
        global _ingest_key_warned
        if not _ingest_key_warned:
            print("[SECURITY] HEALTHKIT_API_KEY 未配置，/api/healthkit/ingest 接受无密钥写入。"
                  "局域网 / Tailscale 内任意设备可写入健康数据，建议配置共享密钥。")
            _ingest_key_warned = True

    from models.health import bulk_upsert_health_metrics, upsert_health_metric
    try:
        payload = request.get_json(force=True, silent=True)
    except Exception:
        payload = None
    if payload is None:
        return jsonify({'error': 'Invalid JSON body'}), 400

    source = request.args.get('source') or request.headers.get('X-Source') or 'apple_health'
    rows = []

    def _norm(rec):
        import re
        from datetime import datetime
        d = rec.get('date') or rec.get('metric_date') or rec.get('startDate') or rec.get('dateValue')
        mt = rec.get('metric_type') or rec.get('type') or rec.get('metricType')
        val = rec.get('value')
        if d and mt is not None and val is not None:
            d_str = str(d).strip()
            # Robust date parsing: ISO 8601, slash/local formats, etc.
            try:
                parsed = datetime.fromisoformat(d_str.replace('Z', '+00:00'))
                d_str = parsed.strftime('%Y-%m-%d')
            except ValueError:
                m = re.search(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})', d_str)
                if m:
                    d_str = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
                else:
                    d_str = d_str[:10]
            return (d_str, str(mt), float(val))
        return None

    if isinstance(payload, list):
        for rec in payload:
            n = _norm(rec)
            if n:
                rows.append(n)
    elif isinstance(payload, dict):
        n = _norm(payload)
        if n:
            rows.append(n)
        # Health Auto Export "nested" style: {"date":"...", "StepCount":12345, "ActiveEnergy":300}
        # Only treat top-level numeric keys as metrics when there is NO explicit
        # metric_type/type (otherwise keys like "value" would be mis-read as a metric).
        has_explicit_type = ('metric_type' in payload) or ('type' in payload)
        if not has_explicit_type:
            date_key = payload.get('date') or payload.get('startDate') or payload.get('metric_date')
            if date_key:
                for k, v in payload.items():
                    if k in ('date', 'metric_date', 'startDate', 'endDate', 'unit', 'source', 'type', 'metric_type'):
                        continue
                    if isinstance(v, (int, float)):
                        rows.append((str(date_key)[:10], str(k), float(v)))

    if not rows:
        return jsonify({'error': 'No valid metric rows found', 'received': payload}), 400

    count = bulk_upsert_health_metrics(rows, source=source)
    return jsonify({'ok': True, 'inserted': count})


@app.route('/api/healthkit/metrics')
def healthkit_metrics():
    """Query stored health metrics by type (default: steps)."""
    metric_type = request.args.get('type', 'steps')
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    from models.health import get_health_metrics
    return jsonify(get_health_metrics(metric_type, from_date, to_date))


@app.route('/api/health-overview')
def health_overview():
    """Combined cross-source daily health series for the dashboard."""
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    if not from_date or not to_date:
        from datetime import datetime, timedelta
        to_date = datetime.now().strftime('%Y-%m-%d')
        from_date = (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d')
    from models.health import get_health_overview
    return jsonify(get_health_overview(from_date, to_date))


@app.route('/api/data-coverage')
def data_coverage():
    """Dates within [from, to] that have a record, used to flag empty days.

    ?kind=meal (default) → only meal_records (餐食) presence, per calendar red-dot
    rule "当天没记餐食就标红点". ?kind=any → union of all log tables.
    """
    from_date = request.args.get('from')
    to_date = request.args.get('to')
    kind = request.args.get('kind', 'meal')
    if not from_date or not to_date:
        return jsonify({'error': 'from and to are required (YYYY-MM-DD)'}), 400
    # (table, date column) — meal/workout check-ins use their own column names
    if kind == 'any':
        tables = (
            ('sleep_records', 'record_date'),
            ('meal_records', 'meal_date'),
            ('medication_records', 'record_date'),
            ('period_records', 'record_date'),
            ('whoop_daily_metrics', 'record_date'),
            ('whoop_workouts', 'record_date'),
            ('workout_checkins', 'workout_date'),
        )
    else:  # meal
        tables = (('meal_records', 'meal_date'),)
    dates = set()
    conn = get_connection()
    try:
        for table, col in tables:
            try:
                rows = conn.execute(
                    f"SELECT DISTINCT {col} FROM {table} "
                    f"WHERE {col} >= ? AND {col} <= ?",
                    (from_date, to_date),
                ).fetchall()
                dates.update(str(r[0])[:10] for r in rows)
            except Exception:
                pass  # older schema missing the table — skip it
    finally:
        conn.close()
    return jsonify({'from': from_date, 'to': to_date, 'kind': kind, 'dates': sorted(dates)})


@app.route('/api/whoop/disconnect', methods=['POST'])
def whoop_disconnect():
    """Disconnect Whoop — remove stored tokens."""
    from whoop.client import WhoopClient
    client = WhoopClient()
    client.disconnect()
    _invalidate_whoop_status_cache()  # 连接状态已翻转，丢掉旧缓存
    return jsonify({'message': 'Whoop disconnected.'})


# ──────────────────────────────────────────────
#  Startup — conflict-free port allocation
# ──────────────────────────────────────────────


def _find_free_port():
    """Let the OS assign a truly free port (guaranteed no conflict).

    Binds a temp socket to port 0, the OS picks an unused port from the
    ephemeral range (49152-65535 on Windows). The socket is closed and
    Flask takes the port immediately after — the window is <1ms.
    """
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('0.0.0.0', 0))
        return s.getsockname()[1]


def _write_port_file(port):
    """Write the active port to .active_port so tools/scripts can read it."""
    import pathlib
    port_file = pathlib.Path(__file__).parent / ".active_port"
    port_file.write_text(str(port), encoding="utf-8")


def _read_port_file():
    """Read a previously saved port (only used when ENV var is set)."""
    import pathlib, os
    port = os.environ.get('PORT', '')
    if port:
        return int(port)
    return 0  # auto-detect


def _open_browser_after_delay(port, delay=2.5):
    """Automatically open the browser after Flask starts (non-blocking)."""
    import threading, time, webbrowser
    def _open():
        time.sleep(delay)
        url = f'http://localhost:{port}'
        print(f"  Auto-opening browser: {url}")
        webbrowser.open(url)
    threading.Thread(target=_open, daemon=True).start()


def _start_server(port):
    """Start the Flask server using waitress (production) or Flask dev."""
    is_cloud = bool(os.environ.get('PORT'))
    if is_cloud:
        # On Render/Railway etc — use waitress (production-grade WSGI)
        host = '0.0.0.0'
        public_url = os.environ.get('RENDER_EXTERNAL_URL', '')
        print("=" * 50)
        print("  Sleep Tracker — Cloud Deployment")
        if public_url:
            print(f"  Public URL: {public_url}")
        print(f"  Binding: {host}:{port}")
        print("=" * 50)
        from waitress import serve
        serve(app, host=host, port=port, threads=12)
    else:
        try:
            app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)
        except OSError as e:
            print(f"[FATAL] Cannot bind to port {port}: {e}")
            sys.exit(1)


def _background_sync_loop(interval_minutes=30):
    """Background Whoop sync — keeps data fresh even when the page is closed.

    Runs in a daemon thread. Pulls the last 2 days of Whoop sleep/recovery data
    on a fixed interval. Failures are logged but never crash the loop, and the
    loop self-terminates if the token becomes invalid (re-auth resumes it).
    """
    import time
    # Lazy imports keep app startup fast and avoid boot-time import errors.
    from whoop.sync import sync_all_whoop
    from whoop.client import WhoopClient

    # Only run if Whoop credentials are configured.
    if not WhoopClient().client_id:
        print("[auto-sync] Whoop not configured — background sync disabled.")
        return

    print(f"[auto-sync] Background sync enabled (every {interval_minutes} min).")
    while True:
        # 避免与手动触发的同步重叠（手动同步会置 _sync_state['running']=True）
        if _sync_state["running"]:
            time.sleep(30)
            continue
        # 未连接时跳过实际的 Whoop 请求，只周期性等待——避免反复尝试刷新已失效的
        # 令牌。用户重新授权后，下一轮循环会自动恢复同步（循环不再因鉴权失败而
        # 退出，解决“重连后仍不自动同步”的老问题）。
        if not WhoopClient().is_authenticated():
            print("[auto-sync] Whoop 未连接 — 跳过（在应用里重新连接后自动恢复）。")
            time.sleep(interval_minutes * 60)
            continue
        try:
            stats = sync_all_whoop(days_back=2)
            # 同样只在真正同步到数据时才刷新 last_sync_at
            _stamp_sync_outcome(stats)
            s = stats.get('sleep', {})
            d = stats.get('daily', {})
            w = stats.get('workouts', {})
            print(f"[auto-sync] OK  sleep={s.get('synced')} daily={d.get('synced')} "
                  f"workouts={w.get('synced')}")
        except PermissionError as e:
            # 鉴权失败：记录具体原因（含 Whoop 原始错误）后继续轮询，不再退出循环。
            # 用户重新授权后循环会自动恢复。
            try:
                _set_meta("last_whoop_sync_error", str(e) or "未连接 Whoop，请重新连接")
            except Exception:
                pass
            print(f"[auto-sync] 鉴权失败，等待下次重试: {e}")
        except Exception as e:
            # Surface the real reason instead of leaving a stale "last sync"
            # line; transient token-refresh failures land here and the next
            # cycle retries automatically.
            try:
                _set_meta("last_whoop_sync_error", str(e)[:300] or "同步出错")
            except Exception:
                pass
            print(f"[auto-sync] sync error: {e}")
        # 每轮同步后检查一次：早上 8 点后今日睡眠还缺、且云端也停更 → 发桌面通知
        try:
            _maybe_notify_missing_sleep()
        except Exception as e:
            print(f"[notify] check failed: {e}")
        time.sleep(interval_minutes * 60)


def _init_and_start(headless=False):
    """Initialize DB and start server."""
    try:
        init_db()
    except Exception as e:
        print(f"[FATAL] Database initialization failed: {e}")
        sys.exit(1)

    # Start background Whoop sync (30-min interval, runs while the server is up).
    # The frontend also polls every 5 min while open, and a daily automation
    # acts as a safety net when the server is fully stopped.
    threading.Thread(target=_background_sync_loop, args=(30,), daemon=True).start()

    # In cloud: use PORT env var (Render sets this)
    # In local: auto-detect free port
    port = int(os.environ.get('PORT', 0)) or _find_free_port()
    _write_port_file(port)

    if not headless and not os.environ.get('PORT'):
        _open_browser_after_delay(port)

    _start_server(port)


# ──────────────────────────────────────────────
#  Dashboard "Today at a glance" (aggregated top card)
# ──────────────────────────────────────────────


def _duration_hours(sleep_time, wake_time):
    """Compute sleep duration in hours from two ISO datetime strings."""
    try:
        from datetime import datetime as _dt
        st = _dt.fromisoformat(sleep_time)
        wt = _dt.fromisoformat(wake_time)
        delta = (wt - st).total_seconds() / 3600.0
        if delta < 0:
            delta += 24.0
        return round(delta, 1)
    except Exception:
        return None


@app.route('/api/dashboard/today', methods=['GET'])
def dashboard_today():
    """Aggregated snapshot for the top 'today at a glance' card."""
    from database import get_connection
    from datetime import datetime
    from whoop.client import WhoopClient

    today = datetime.now().strftime('%Y-%m-%d')
    result = {
        'last_sleep': None,
        'today_meals': {'count': 0, 'types': []},
        'cycle': period_models.get_cycle_summary(),
        'whoop': {'authenticated': False, 'last_sync_date': None},
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M'),
    }

    conn = None
    try:
        conn = get_connection()
        cur = conn.execute(
            "SELECT record_date, record_type, sleep_time, wake_time, "
            "classification, sleep_quality, device_score "
            "FROM sleep_records ORDER BY record_date DESC, id DESC LIMIT 1"
        )
        row = cur.fetchone()
        if row:
            rec = {c: row[c] for c in row.keys()}
            result['last_sleep'] = {
                'record_date': rec.get('record_date'),
                'record_type': rec.get('record_type'),
                'hours': _duration_hours(rec.get('sleep_time'), rec.get('wake_time')),
                'quality': rec.get('sleep_quality'),
                'classification': rec.get('classification'),
                'device_score': rec.get('device_score'),
            }

        cur = conn.execute(
            "SELECT meal_type FROM meal_records WHERE meal_date = ?", (today,)
        )
        types = [r[0] for r in cur.fetchall()]
        result['today_meals'] = {'count': len(types), 'types': types}

        cur = conn.execute("SELECT MAX(record_date) FROM whoop_daily_metrics")
        mx = cur.fetchone()
        result['whoop']['last_sync_date'] = mx[0] if mx else None
    except Exception as e:
        print('[dashboard] db error:', e)
    finally:
        if conn:
            conn.close()

    try:
        result['whoop']['authenticated'] = WhoopClient().is_authenticated()
    except Exception:
        result['whoop']['authenticated'] = False

    return jsonify(result)


@app.route('/api/export', methods=['GET'])
def export_data():
    """Dump all tables as a downloadable JSON backup."""
    from database import get_connection
    from datetime import datetime
    TABLES = ['sleep_records', 'meal_records', 'period_records',
              'whoop_daily_metrics', 'whoop_workouts', 'health_metrics', 'whoop_tokens',
              'medication_records', 'medication_categories', 'quick_meds']
    conn = get_connection()
    data = {'version': 1, 'exported_at': datetime.now().isoformat(), 'tables': {}}
    try:
        for t in TABLES:
            cur = conn.execute(f"SELECT * FROM {t}")
            out = []
            for r in cur.fetchall():
                if hasattr(r, 'keys'):
                    out.append({k: r[k] for k in r.keys()})
                else:
                    out.append(dict(r))
            data['tables'][t] = out
    finally:
        conn.close()
    resp = jsonify(data)
    resp.headers['Content-Disposition'] = (
        'attachment; filename=sleep-tracker-backup.json'
    )
    return resp


@app.route('/api/import', methods=['POST'])
def import_data():
    """Restore all tables from an exported JSON backup (upsert by primary key)."""
    from database import get_connection
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict) or 'tables' not in payload:
        return jsonify({'error': '无效的备份文件'}), 400

    TABLES = ['sleep_records', 'meal_records', 'period_records',
              'whoop_daily_metrics', 'whoop_workouts', 'health_metrics', 'whoop_tokens',
              'medication_records', 'medication_categories', 'quick_meds']
    summary = {}
    conn = get_connection()
    try:
        for t in TABLES:
            rows = payload['tables'].get(t)
            if not isinstance(rows, list) or not rows:
                continue
            cols = list(rows[0].keys())
            col_str = ','.join(cols)
            placeholders = ','.join(['?'] * len(cols))
            conn.executemany(
                f"INSERT OR REPLACE INTO {t} ({col_str}) VALUES ({placeholders})",
                [tuple(r.get(c) for c in cols) for r in rows]
            )
            summary[t] = len(rows)
        conn.commit()
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return jsonify({'ok': True, 'summary': summary})


if __name__ == '__main__':
    headless = bool(os.environ.get('HEADLESS', ''))
    _init_and_start(headless=headless)