import os
import io
import re
import uuid
import requests
import firebase_admin

from PIL import Image, ImageOps
from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException, Request
from google.api_core.exceptions import AlreadyExists, FailedPrecondition
from collections import OrderedDict
from threading import Lock
from time import monotonic
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import auth, firestore, messaging
import logging

firebase_admin.initialize_app(
    options={"projectId": "smart-menu-hadbai"}
)

db = firestore.client()
app = FastAPI(title="SMART MENU Images")

Image.MAX_IMAGE_PIXELS = 20000000

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://smart-menu-hadbai.web.app"],
    allow_origin_regex=r"^http://(?:localhost|127\.0\.0\.1):[0-9]+$",
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)

@app.get("/")
def home():
    return {
        "service": "SMART MENU Images",
        "status": "online"
    }

@app.post("/upload")
def upload(
    restaurant_id: str = Form(...),
    file: UploadFile = File(...),
    authorization: str = Header(default="")
):
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Authentication required")

    try:
        token = authorization.split(" ", 1)[1]
        user = auth.verify_id_token(token, check_revoked=True)
    except Exception:
        raise HTTPException(401, "Invalid session")

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", restaurant_id):
        raise HTTPException(400, "Invalid restaurant ID")

    doc = db.collection("restaurants").document(restaurant_id).get()

    if not doc.exists:
        raise HTTPException(404, "Restaurant not found")

    restaurant = doc.to_dict()

    if restaurant.get("ownerUid") != user["uid"]:
        raise HTTPException(403, "Access denied")

    if restaurant.get("active") is not True:
        raise HTTPException(403, "Restaurant inactive")

    raw = file.file.read(5 * 1024 * 1024 + 1)

    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(413, "Image too large")

    try:
        image = Image.open(io.BytesIO(raw))
        image = ImageOps.exif_transpose(image)
        image = image.convert("RGB")
        image.thumbnail((1200, 1200))

        output = io.BytesIO()
        image.save(output, format="JPEG", quality=82)
        output.seek(0)
    except Exception:
        raise HTTPException(400, "Invalid image")

    private_key = os.environ.get("IMAGEKIT_PRIVATE_KEY")

    if not private_key:
        raise HTTPException(503, "Storage not configured")

    filename = uuid.uuid4().hex + ".jpg"

    try:
        response = requests.post(
            "https://upload.imagekit.io/api/v1/files/upload",
            auth=(private_key, ""),
            files={
                "file": (filename, output, "image/jpeg")
            },
            data={
                "fileName": filename,
                "folder": "/smart_menu/" + restaurant_id,
                "useUniqueFileName": "true"
            },
            timeout=40
        )
    except requests.RequestException:
        raise HTTPException(502, "Storage unavailable")

    if not response.ok:
        raise HTTPException(502, "Image upload failed")

    result = response.json()

    return {
        "success": True,
        "url": result["url"],
        "fileId": result["fileId"]
    }


# SMART MENU ORDERS V1
from datetime import datetime as order_datetime, timezone as order_timezone, timedelta as order_timedelta
from decimal import Decimal as OrderDecimal, ROUND_HALF_UP as ORDER_ROUND
from google.cloud.firestore import transactional as order_transactional
from pydantic import BaseModel as OrderBaseModel, Field as OrderField, StrictInt as OrderStrictInt

class OrderLineInput(OrderBaseModel):
    id: str = OrderField(min_length=1, max_length=100)
    quantity: OrderStrictInt = OrderField(ge=1, le=20)

class NewRestaurantOrder(OrderBaseModel):
    restaurantId: str = OrderField(min_length=1, max_length=80)
    requestId: str = OrderField(min_length=20, max_length=20)
    customerName: str = OrderField(min_length=1, max_length=80)
    phone: str = OrderField(min_length=7, max_length=24)
    notes: str = OrderField(default='', max_length=300)
    service: str = OrderField(default='pickup', max_length=20)
    deliveryAddress: str = OrderField(default='', max_length=300)
    latitude: float | None = OrderField(default=None, ge=-90, le=90)
    longitude: float | None = OrderField(default=None, ge=-180, le=180)
    items: list[OrderLineInput] = OrderField(min_length=1, max_length=20)
    expectedTotalHalalas: OrderStrictInt = OrderField(ge=1, le=10000000)


def order_check_id(restaurant_id, request_id):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', restaurant_id) or not re.fullmatch(r'[A-Za-z0-9]{20}', request_id):
        raise HTTPException(400, 'Invalid order reference')


def order_summary(data, request_id):
    # The unguessable order request ID acts as the tracking credential.
    # Never expose customer name, phone, delivery address, or driver UID here.
    status = data['status']
    result = {
        'id': request_id, 'number': str(data.get('orderNumber') or request_id[-6:].upper()),
        'status': status, 'totalHalalas': data['totalHalalas'],
        'restaurantName': data.get('restaurantName', ''), 'service': data.get('service', 'pickup'),
        'items': [{k: i.get(k) for k in ('name', 'quantity', 'unitHalalas', 'subtotalHalalas')}
                  for i in data.get('items', []) if isinstance(i, dict)],
        'mealsTotalHalalas': data.get('mealsTotalHalalas'),
        'deliveryFeeHalalas': data.get('deliveryFeeHalalas', 0),
        'customerMessage': data.get('customerMessage', ''),
        'prepMinutes': data.get('prepMinutes'),
        'rating': data.get('rating'), 'driverRating': data.get('driverRating'),
        'driverName': data.get('driverName') if data.get('service') == 'delivery' else None,
        'driverAccepted': bool(data.get('driverAcceptedAt')),
    }
    for k in ('acceptedAt', 'estimatedReadyAt', 'createdAt'):
        value = data.get(k)
        if isinstance(value, order_datetime):
            result[k] = value.isoformat()
    if status in ('delivering', 'arrived') and data.get('service') == 'delivery':
        for k in ('driverLatitude', 'driverLongitude'):
            value = data.get(k)
            if isinstance(value, (int, float)):
                result[k] = value
        at = data.get('driverLocationAt')
        if isinstance(at, order_datetime):
            result['driverLocationAt'] = at.isoformat()
    return result


@app.post('/orders')
def create_restaurant_order(body: NewRestaurantOrder):
    rid, oid = body.restaurantId, body.requestId
    order_check_id(rid, oid)
    name = body.customerName.strip()
    phone = body.phone.strip()
    if not name or not re.fullmatch(r'[+0-9\s()-]{7,24}', phone) or not 7 <= len(re.sub(r'\D', '', phone)) <= 15:
        raise HTTPException(400, 'Invalid customer details')
    if body.service not in ('pickup', 'dine_in', 'delivery') or len({i.id for i in body.items}) != len(body.items):
        raise HTTPException(400, 'Invalid order items')
    rest_ref = db.collection('restaurants').document(rid)
    menu_ref = db.collection('public_menus').document(rid)
    order_ref = rest_ref.collection('orders').document(oid)
    limit_ref = rest_ref.collection('_order_limits').document('minute')
    sequence_ref = rest_ref.collection('_order_limits').document('sequence_v5')

    @order_transactional
    def save(tx):
        existing = order_ref.get(transaction=tx)
        if existing.exists:
            return order_summary(existing.to_dict(), oid)
        restaurant = rest_ref.get(transaction=tx).to_dict() or {}
        menu = menu_ref.get(transaction=tx).to_dict() or {}
        limit_data = limit_ref.get(transaction=tx).to_dict() or {}
        sequence = sequence_ref.get(transaction=tx).to_dict() or {}
        number = int(sequence.get("last", 0)) + 1
        now = order_datetime.now(order_timezone.utc)
        if restaurant.get('active') is not True or menu.get('active') is not True:
            raise HTTPException(403, 'Restaurant inactive')
        if restaurant.get('acceptingOrders', True) is not True:
            raise HTTPException(403, 'Restaurant paused orders')
        for record in (restaurant, menu):
            end = record.get('subscriptionEndsAt')
            if end is not None and (not isinstance(end, order_datetime) or end <= now):
                raise HTTPException(403, 'Subscription expired')
        start = limit_data.get('start')
        count = limit_data.get('count', 0)
        if not isinstance(start, order_datetime) or now - start >= order_timedelta(minutes=1):
            start, count = now, 0
        if count >= 30:
            raise HTTPException(429, 'Too many orders, try again shortly')
        by_id = {str(i.get('id')): i for i in menu.get('items', []) if isinstance(i, dict)}
        items = []
        total = 0
        for requested in body.items:
            item = by_id.get(requested.id)
            if not item or item.get('available') is False:
                raise HTTPException(409, 'Meal no longer available')
            try:
                price = int((OrderDecimal(str(item['price'])) * 100).quantize(OrderDecimal('1'), rounding=ORDER_ROUND))
            except (KeyError, ValueError, ArithmeticError):
                raise HTTPException(409, 'Invalid meal price')
            if price <= 0:
                raise HTTPException(409, 'Invalid meal price')
            subtotal = price * requested.quantity
            total += subtotal
            items.append({'id': requested.id, 'name': str(item.get('name', ''))[:150], 'quantity': requested.quantity, 'unitHalalas': price, 'subtotalHalalas': subtotal})
        meals_total = total
        delivery_fee = 0

        if body.service == 'delivery':
            if restaurant.get('deliveryEnabled') is not True:
                raise HTTPException(403, 'Delivery unavailable')
            min_delivery = restaurant.get('minDeliveryHalalas', 0)
            if type(min_delivery) is not int or not 0 <= min_delivery <= 1000000:
                raise HTTPException(409, 'Invalid delivery minimum')
            if meals_total < min_delivery:
                raise HTTPException(400, 'Delivery minimum not met')

            if (body.latitude is None) != (body.longitude is None):
                raise HTTPException(400, 'Invalid location')

            if not body.deliveryAddress.strip() and body.latitude is None:
                raise HTTPException(400, 'Delivery location required')

            delivery_fee = restaurant.get('deliveryFeeHalalas', 0)

            if type(delivery_fee) is not int or not 0 <= delivery_fee <= 100000:
                raise HTTPException(409, 'Invalid delivery fee')

            total += delivery_fee

        if total != body.expectedTotalHalalas:
            raise HTTPException(409, 'Menu prices changed')
        data = {'restaurantId': rid, 'restaurantName': str(restaurant.get('name', '')), 'customerName': name, 'phone': phone, 'notes': body.notes.strip(), 'service': body.service, 'items': items, 'totalHalalas': total, 'status': 'new', 'createdAt': firestore.SERVER_TIMESTAMP, 'updatedAt': firestore.SERVER_TIMESTAMP}
        data.update({
            'mealsTotalHalalas': meals_total,
            'deliveryFeeHalalas': delivery_fee,
            'deliveryAddress': body.deliveryAddress.strip() if body.service == 'delivery' else '',
            'latitude': body.latitude if body.service == 'delivery' else None,
            'longitude': body.longitude if body.service == 'delivery' else None
        })
        data["orderNumber"] = number
        tx.create(order_ref, data)
        tx.set(sequence_ref, {"last": number})
        tx.set(limit_ref, {'start': start, 'count': count + 1})
        return order_summary(data, oid)

    return save(db.transaction())


@app.get('/orders/{restaurant_id}/{request_id}')
def restaurant_order_status(restaurant_id: str, request_id: str):
    order_check_id(restaurant_id, request_id)
    snap = db.collection('restaurants').document(restaurant_id).collection('orders').document(request_id).get()
    if not snap.exists:
        raise HTTPException(404, 'Order not found')
    return order_summary(snap.to_dict(), request_id)


# SMART MENU DELIVERY V1

class DeliverySettings(OrderBaseModel):
    enabled: bool
    feeHalalas: OrderStrictInt = OrderField(ge=0, le=100000)


@app.get('/delivery/{restaurant_id}')
def get_delivery(restaurant_id: str):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', restaurant_id):
        raise HTTPException(400, 'Invalid restaurant ID')

    snap = db.collection('restaurants').document(restaurant_id).get()

    if not snap.exists:
        raise HTTPException(404, 'Restaurant not found')

    data = snap.to_dict()

    return {
        'enabled': data.get('active') is True and data.get('deliveryEnabled') is True,
        'feeHalalas': data.get('deliveryFeeHalalas', 0),
        'acceptingOrders': data.get('active') is True and data.get('acceptingOrders', True) is True,
        'minDeliveryHalalas': data.get('minDeliveryHalalas', 0)
    }


@app.post('/delivery/{restaurant_id}')
def update_delivery(
    restaurant_id: str,
    body: DeliverySettings,
    authorization: str = Header(default='')
):
    if not authorization.startswith('Bearer '):
        raise HTTPException(401, 'Authentication required')

    try:
        user = auth.verify_id_token(
            authorization.split(' ', 1)[1],
            check_revoked=True
        )
    except Exception:
        raise HTTPException(401, 'Invalid session')

    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', restaurant_id):
        raise HTTPException(400, 'Invalid restaurant ID')

    ref = db.collection('restaurants').document(restaurant_id)
    snap = ref.get()

    if not snap.exists:
        raise HTTPException(404, 'Restaurant not found')

    if snap.to_dict().get('ownerUid') != user['uid']:
        raise HTTPException(403, 'Access denied')

    ref.update({
        'deliveryEnabled': body.enabled,
        'deliveryFeeHalalas': body.feeHalalas
    })

    return {'success': True}


# V8 owner order availability and customer ratings.
class V8OrderSettings(OrderBaseModel):
    acceptingOrders: bool
    minDeliveryHalalas: OrderStrictInt = OrderField(ge=0, le=1000000)

@app.post('/v8/owner/{rid}/order-settings')
def v8_order_settings(rid: str, body: V8OrderSettings, authorization: str=Header(default='')):
    uid = driver_uid(authorization)
    ref = driver_rest(rid)
    @order_transactional
    def save(tx):
        rest = ref.get(transaction=tx).to_dict() or {}
        if rest.get('ownerUid') != uid or rest.get('active') is not True:
            raise HTTPException(403, 'Denied')
        tx.update(ref, {'acceptingOrders': body.acceptingOrders,
                        'minDeliveryHalalas': body.minDeliveryHalalas})
        return {'success': True}
    return save(db.transaction())

class V8CustomerRating(OrderBaseModel):
    rating: OrderStrictInt = OrderField(ge=1, le=5)
    driverRating: OrderStrictInt | None = OrderField(default=None, ge=1, le=5)

@app.post('/v8/orders/{rid}/{oid}/rating')
def v8_customer_rating(rid: str, oid: str, body: V8CustomerRating):
    order_check_id(rid, oid)
    ref = db.collection('restaurants').document(rid).collection('orders').document(oid)
    @order_transactional
    def save(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise HTTPException(404, 'Order not found')
        data = snap.to_dict() or {}
        if data.get('status') != 'completed':
            raise HTTPException(409, 'Order not completed')
        if data.get('rating') is not None:
            return order_summary(data, oid)
        if body.driverRating is not None and (data.get('service') != 'delivery' or not data.get('driverUid')):
            raise HTTPException(400, 'Driver rating not applicable')
        patch = {'rating': body.rating, 'ratingAt': firestore.SERVER_TIMESTAMP}
        if body.driverRating is not None:
            patch['driverRating'] = body.driverRating
        tx.update(ref, patch)
        return order_summary({**data, **patch}, oid)
    return save(db.transaction())


# Append to main.py; uses existing Firebase initialization.
class DriverRegistration(OrderBaseModel):
    email: str = OrderField(min_length=5,max_length=254)
    name: str = OrderField(min_length=1,max_length=80)

class DriverAction(OrderBaseModel):
    action: str
    latitude: float | None = OrderField(default=None,ge=-90,le=90)
    longitude: float | None = OrderField(default=None,ge=-180,le=180)

def driver_uid(authorization):
    try:
        if not authorization.startswith('Bearer '): raise ValueError()
        return auth.verify_id_token(authorization[7:],check_revoked=True)['uid']
    except Exception:
        raise HTTPException(401,'Invalid session')

def driver_rest(rid):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',rid): raise HTTPException(400,'Invalid restaurant')
    return db.collection('restaurants').document(rid)

@app.get('/v2/drivers/{rid}/orders')
def driver_orders(rid: str, authorization: str=Header(default='')):
    uid=driver_uid(authorization); ref=driver_rest(rid)
    if (ref.get().to_dict() or {}).get('active') is not True: raise HTTPException(403,'Inactive')
    profile = ref.collection('drivers').document(uid).get().to_dict() or {}
    if profile.get('active') is not True or profile.get('mustChangePassword') is True: raise HTTPException(403,'Denied')
    ref.collection('drivers').document(uid).update({'lastSeenAt':firestore.SERVER_TIMESTAMP})
    result=[]
    for status in ('ready','delivering','arrived','completed'):
        query=ref.collection('orders').where('status','==',status)
        if status!='ready': query=query.where('driverUid','==',uid)
        for snap in query.stream():
            d=snap.to_dict()
            if d.get('service')!='delivery' or (d.get('driverUid') and d['driverUid']!=uid): continue
            if status == 'ready' and uid in (d.get('declinedDriverUids') or []): continue
            item={'id':snap.id,'status':status,'assigned':d.get('driverUid')==uid,'accepted':d.get('driverUid')==uid and bool(d.get('driverAcceptedAt')),'createdAt':d['createdAt'].isoformat() if d.get('createdAt') else None,'deliveredAt':d['deliveredAt'].isoformat() if d.get('deliveredAt') else None}
            item.update({k: d.get(k) for k in ('orderNumber','items','totalHalalas','mealsTotalHalalas','deliveryFeeHalalas')})
            if item['assigned'] and status!='completed':
                item.update({k:d.get(k) for k in ('latitude','longitude','deliveryAddress')})
                if status=='arrived': item['phone']=d.get('phone')
            result.append(item)
    result.sort(key=lambda x: x.get('deliveredAt') or x.get('createdAt') or '', reverse=True)
    return result

@app.post('/v2/drivers/{rid}/orders/{oid}')
def driver_action(rid: str, oid: str, body: DriverAction, authorization: str=Header(default='')):
    uid=driver_uid(authorization); order_check_id(rid,oid); ref=driver_rest(rid)
    order=ref.collection('orders').document(oid); driver=ref.collection('drivers').document(uid)
    @order_transactional
    def apply(tx):
        rest=ref.get(transaction=tx).to_dict() or {}; profile=driver.get(transaction=tx).to_dict() or {}; d=order.get(transaction=tx).to_dict() or {}
        if rest.get('active') is not True or profile.get('active') is not True or profile.get('mustChangePassword') is True: raise HTTPException(403,'Denied')
        if d.get('service')!='delivery': raise HTTPException(404,'Not found')
        a=body.action; status=d.get('status'); assigned=d.get('driverUid'); patch={'updatedAt':firestore.SERVER_TIMESTAMP}
        declined = d.get('declinedDriverUids') or []
        if a=='accept' and status=='ready' and assigned in (None, '', uid) and not d.get('driverAcceptedAt') and uid not in declined:
            patch.update(driverUid=uid,driverName=profile['name'],driverAcceptedAt=firestore.SERVER_TIMESTAMP)
        elif a=='reject' and status=='ready' and assigned in (None, '', uid) and not d.get('driverAcceptedAt'):
            if uid in declined:
                return {'success':True}
            patch.update(
                declinedDriverUids=firestore.ArrayUnion([uid]),
                lastDriverDeclineName=str(profile.get('name', ''))[:80],
                lastDriverDeclineAt=firestore.SERVER_TIMESTAMP)
            if assigned==uid:
                patch.update(
                    driverUid=firestore.DELETE_FIELD,
                    driverName=firestore.DELETE_FIELD,
                    driverAcceptedAt=firestore.DELETE_FIELD)
        elif assigned!=uid: raise HTTPException(409,'Unavailable')
        elif a=='start' and status=='ready' and d.get('driverAcceptedAt'): patch.update(status='delivering',deliveryStartedAt=firestore.SERVER_TIMESTAMP)
        elif a=='location' and status in ('delivering','arrived') and body.latitude is not None and body.longitude is not None:
            patch.update(driverLatitude=body.latitude,driverLongitude=body.longitude,driverLocationAt=firestore.SERVER_TIMESTAMP)
        elif a=='arrive' and status=='delivering': patch.update(status='arrived',arrivedAt=firestore.SERVER_TIMESTAMP)
        elif a=='complete' and status=='arrived': patch.update(status='completed',deliveredAt=firestore.SERVER_TIMESTAMP,driverLatitude=firestore.DELETE_FIELD,driverLongitude=firestore.DELETE_FIELD,driverLocationAt=firestore.DELETE_FIELD)
        else: raise HTTPException(409,'Invalid transition')
        tx.update(order,patch); return {'success':True}
    return apply(db.transaction())


# DRIVER_PROFILE_V3
@app.get('/v2/drivers/me')
def driver_profile_v3(authorization: str=Header(default='')):
    uid = driver_uid(authorization)
    matches = []
    for snap in db.collection_group('drivers').where('active', '==', True).stream():
        if snap.id != uid:
            continue
        ref = snap.reference.parent.parent
        if ref is None or ref.parent.id != 'restaurants':
            continue
        if (ref.get().to_dict() or {}).get('active') is True:
            matches.append(ref.id)
    if len(matches) != 1:
        raise HTTPException(403, 'Exactly one active restaurant required')
    return {'restaurantId': matches[0]}

# DRIVER_V4: scoped usernames, server-managed provisioning.
class DriverV4Create(OrderBaseModel):
    username: str = OrderField(min_length=3,max_length=32)
    name: str = OrderField(min_length=1,max_length=80)
    password: str | None = OrderField(default=None,min_length=8,max_length=128)

class DriverV4Password(OrderBaseModel):
    password: str = OrderField(min_length=8,max_length=128)


# DRIVER V7: one application for every restaurant. The lookup never receives a
# password. Firebase Auth still verifies the password and restaurant membership.
class DriverLoginLookup(OrderBaseModel):
    username: str = OrderField(min_length=3, max_length=32)

_driver_lookup_lock = Lock()
_driver_lookup_windows = OrderedDict()

def driver_lookup_limit(request: Request):
    # Per-process, per-peer limit. In a multi-instance deployment also configure
    # shared rate limiting at the gateway. Do not trust arbitrary forwarded headers.
    key = request.client.host if request.client else 'unknown'
    now = monotonic()
    with _driver_lookup_lock:
        while _driver_lookup_windows:
            first_key, (first_start, _) = next(iter(_driver_lookup_windows.items()))
            if now - first_start < 60:
                break
            _driver_lookup_windows.pop(first_key)
        start, count = _driver_lookup_windows.get(key, (now, 0))
        if now - start >= 60:
            start, count = now, 0
        if count >= 30:
            raise HTTPException(429, 'Too many requests')
        if key not in _driver_lookup_windows and len(_driver_lookup_windows) >= 4096:
            raise HTTPException(429, 'Too many requests')
        _driver_lookup_windows[key] = (start, count + 1)

def driver_username_matches(username):
    # Prefer a collection-group index. For small existing deployments without
    # that index, fall back to normal collection queries, with a hard scan cap.
    try:
        snapshots = list(db.collection_group('drivers').where('username', '==', username).stream())
    except FailedPrecondition:
        restaurants = list(db.collection('restaurants').limit(101).stream())
        if len(restaurants) > 100:
            raise HTTPException(503, 'Driver username index required')
        snapshots = []
        for rest in restaurants:
            snapshots.extend(rest.reference.collection('drivers').where('username', '==', username).stream())
    result = []
    for snap in snapshots:
        rest = snap.reference.parent.parent
        if rest is not None and rest.parent.id == 'restaurants' and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', rest.id):
            result.append((rest, snap))
    return result

@app.post('/v7/drivers/resolve')
def driver_v7_resolve(body: DriverLoginLookup, request: Request):
    driver_lookup_limit(request)
    username = body.username.strip().lower()
    if not re.fullmatch(r'[a-z0-9_]{3,32}', username):
        raise HTTPException(404, 'Driver not found')
    matches = driver_username_matches(username)
    if len(matches) > 1:
        raise HTTPException(409, 'Ambiguous driver username')
    if len(matches) != 1:
        raise HTTPException(404, 'Driver not found')
    ref, snap = matches[0]
    if (snap.to_dict() or {}).get('active') is not True or (ref.get().to_dict() or {}).get('active') is not True:
        raise HTTPException(404, 'Driver not found')
    return {'restaurantId': ref.id}

@app.get('/v7/drivers/session')
def driver_v7_session(authorization: str=Header(default='')):
    uid = driver_uid(authorization)
    user = auth.get_user(uid)
    identity = re.fullmatch(r'driver\.([a-z0-9_-]{1,80})\.([a-z0-9_]{3,32})@smart-menu\.invalid', user.email or '')
    if not identity:
        raise HTTPException(403, 'Denied')
    rid_lower, username = identity.groups()
    matches = [(ref, snap) for ref, snap in driver_username_matches(username)
               if snap.id == uid and ref.id.lower() == rid_lower]
    if len(matches) != 1:
        raise HTTPException(403, 'Denied')
    ref, snap = matches[0]
    if (snap.to_dict() or {}).get('active') is not True or (ref.get().to_dict() or {}).get('active') is not True:
        raise HTTPException(403, 'Denied')
    return {'restaurantId': ref.id}

@app.post('/v4/drivers/{rid}/create')
def driver_v4_create(rid: str, body: DriverV4Create, authorization: str=Header(default='')):
    import secrets
    uid = driver_uid(authorization)
    ref = driver_rest(rid)
    rest = ref.get().to_dict() or {}
    if rest.get('ownerUid') != uid or rest.get('active') is not True:
        raise HTTPException(403,'Denied')
    username = body.username.strip().lower()
    if not re.fullmatch(r'[a-z0-9_]{3,32}',username) or not body.name.strip():
        raise HTTPException(400,'Invalid username')
    email = f'driver.{rid.lower()}.{username}@smart-menu.invalid'
    temporary = body.password or secrets.token_urlsafe(18)
    # A document-create reservation serializes new global usernames even when
    # two different restaurant owners attempt creation concurrently.
    reservation = db.collection('_driver_username_reservations').document(username)
    try:
        reservation.create({'restaurantId': rid, 'createdAt': firestore.SERVER_TIMESTAMP})
    except AlreadyExists:
        raise HTTPException(409, 'Username already exists')
    keep_reservation = False
    try:
        # Include older accounts that were created before this reservation system.
        if driver_username_matches(username):
            raise HTTPException(409, 'Username already exists')
        try:
            user = auth.create_user(email=email, password=temporary)
        except auth.EmailAlreadyExistsError:
            raise HTTPException(409, 'Username already exists')
        try:
            ref.collection('drivers').document(user.uid).create({
                'name': body.name.strip(), 'active': True, 'mustChangePassword': True,
                'username': username})
        except Exception:
            # If cleanup itself fails, preserve the reservation for manual review.
            keep_reservation = True
            auth.delete_user(user.uid)
            keep_reservation = False
            raise
        keep_reservation = True
        return {'temporaryPassword': temporary}
    finally:
        if not keep_reservation:
            reservation.delete()


@app.get('/v4/drivers/{rid}/profile')
def driver_v4_profile(rid: str, authorization: str=Header(default='')):
    uid = driver_uid(authorization)
    ref = driver_rest(rid)
    p = ref.collection('drivers').document(uid).get().to_dict() or {}
    if (ref.get().to_dict() or {}).get('active') is not True or p.get('active') is not True:
        raise HTTPException(403,'Denied')
    return {'mustChangePassword':p.get('mustChangePassword') is True, 'name':p.get('name',''), 'username':p.get('username',''), 'restaurantName':(ref.get().to_dict() or {}).get('name',''), 'restaurantId':rid}

@app.post('/v4/drivers/{rid}/password')
def driver_v4_password(rid: str, body: DriverV4Password, authorization: str=Header(default='')):
    uid = driver_uid(authorization)
    ref = driver_rest(rid)
    profile = ref.collection('drivers').document(uid)
    if (ref.get().to_dict() or {}).get('active') is not True or (profile.get().to_dict() or {}).get('active') is not True:
        raise HTTPException(403,'Denied')
    auth.update_user(uid,password=body.password)
    auth.revoke_refresh_tokens(uid)
    profile.update({'mustChangePassword':False})
    return {'success':True}


# OWNER_API_V5

class OwnerV5Action(OrderBaseModel):
    action: str
    driverUid: str | None = None
    prepMinutes: OrderStrictInt | None = OrderField(default=None, ge=5, le=180)
    customerMessage: str | None = OrderField(default=None, max_length=240)


@app.get('/v5/owner/{rid}/drivers')
def owner_v5_drivers(
    rid: str,
    authorization: str = Header(default='')
):
    uid = driver_uid(authorization)
    ref = driver_rest(rid)
    rest = ref.get().to_dict() or {}

    if rest.get('ownerUid') != uid or rest.get('active') is not True:
        raise HTTPException(403, 'Denied')

    result = []
    for snap in ref.collection('drivers').stream():
        d = snap.to_dict() or {}
        if d.get('active') is True:
            result.append({
                'uid': snap.id,
                'name': d.get('name', ''),
                'username': d.get('username', '')
            })

    return result


@app.post('/v5/owner/{rid}/orders/{oid}')
def owner_v5_order(
    rid: str,
    oid: str,
    body: OwnerV5Action,
    authorization: str = Header(default='')
):
    uid = driver_uid(authorization)
    order_check_id(rid, oid)
    ref = driver_rest(rid)
    order = ref.collection('orders').document(oid)

    @order_transactional
    def apply(tx):
        rest = ref.get(transaction=tx).to_dict() or {}

        if rest.get('ownerUid') != uid or rest.get('active') is not True:
            raise HTTPException(403, 'Denied')

        snap = order.get(transaction=tx)
        if not snap.exists:
            raise HTTPException(404, 'Order not found')

        d = snap.to_dict()
        status = d.get('status')
        action = body.action
        patch = {'updatedAt': firestore.SERVER_TIMESTAMP}

        if body.customerMessage is not None:
            patch['customerMessage'] = body.customerMessage.strip()
        if action == 'message':
            if status in ('completed', 'rejected') or not body.customerMessage or not body.customerMessage.strip():
                raise HTTPException(409, 'Cannot send message')
        elif action == 'assign':
            if (
                status != 'ready'
                or d.get('service') != 'delivery'
                or d.get('driverAcceptedAt')
            ):
                raise HTTPException(409, 'Cannot assign order')

            did = body.driverUid or ''

            if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', did):
                raise HTTPException(400, 'Invalid driver')

            if did in (d.get('declinedDriverUids') or []):
                raise HTTPException(409, 'Driver already declined')
            profile = (
                ref.collection('drivers')
                .document(did)
                .get(transaction=tx)
                .to_dict() or {}
            )

            if profile.get('active') is not True or profile.get('mustChangePassword') is True:
                raise HTTPException(403, 'Inactive driver')

            patch.update({
                'driverUid': did,
                'driverName': profile.get('name', ''),
                'driverAcceptedAt': firestore.DELETE_FIELD
            })

        else:
            allowed = {
                'new': {'accepted', 'rejected'},
                'accepted': {'preparing', 'rejected'},
                'preparing': {'ready'},
                'ready': {'completed'}
            }

            if action not in allowed.get(status, set()):
                raise HTTPException(409, 'Invalid transition')

            if action == 'completed' and d.get('service') == 'delivery':
                raise HTTPException(409, 'Driver must complete delivery')

            patch['status'] = action
            if action == 'accepted':
                patch['acceptedAt'] = firestore.SERVER_TIMESTAMP
                if body.prepMinutes is not None:
                    patch['prepMinutes'] = body.prepMinutes
                    patch['estimatedReadyAt'] = order_datetime.now(order_timezone.utc) + order_timedelta(minutes=body.prepMinutes)

            if action == 'completed':
                patch['completedAt'] = firestore.SERVER_TIMESTAMP

        tx.update(order, patch)
        return {'success': True}

    result = apply(db.transaction())
    if body.action == 'assign':
        try:
            send_driver_push(ref, body.driverUid, oid)
        except Exception:
            logging.exception('Driver push failed after assignment')
    return result



class DriverPushToken(OrderBaseModel):
    token: str = OrderField(min_length=20,max_length=4096)

@app.post('/v4/drivers/{rid}/push-token')
def driver_push_token(rid: str, body: DriverPushToken, authorization: str=Header(default='')):
    uid = driver_uid(authorization)
    ref = driver_rest(rid)
    driver = ref.collection('drivers').document(uid)
    p = driver.get().to_dict() or {}
    if (ref.get().to_dict() or {}).get('active') is not True or p.get('active') is not True or p.get('mustChangePassword') is True:
        raise HTTPException(403,'Denied')
    db.collection('driverPushPrivate').document(uid).set({'restaurantId':rid,'token':body.token,'updatedAt':firestore.SERVER_TIMESTAMP})
    return {'success':True}

def send_driver_push(ref, uid, oid):
    rest = ref.get().to_dict() or {}
    p = ref.collection('drivers').document(uid).get().to_dict() or {}
    order = ref.collection('orders').document(oid).get().to_dict() or {}
    if rest.get('active') is not True or p.get('active') is not True or p.get('mustChangePassword') is True or order.get('driverUid') != uid or order.get('status') != 'ready':
        return
    token = db.collection('driverPushPrivate').document(uid).get().to_dict() or {}
    if token.get('restaurantId') != ref.id or not token.get('token'):
        return
    messaging.send(messaging.Message(token=token['token'], notification=messaging.Notification(title='طلب توصيل جديد',body=str(rest.get('name') or 'سمارت منيو')), data={'restaurantId':ref.id,'driverUid':uid,'orderId':oid}, android=messaging.AndroidConfig(priority='high',notification=messaging.AndroidNotification(sound='default',tag=oid))))


# V6.1 owner-scoped account administration
class DriverResetRequest(OrderBaseModel):
    username: str = OrderField(min_length=3,max_length=32)

class DriverManage(OrderBaseModel):
    action: str
    password: str | None = OrderField(default=None,min_length=8,max_length=128)


def owner_driver_ref(rid, authorization):
    uid = driver_uid(authorization)
    ref = driver_rest(rid)
    rest = ref.get().to_dict() or {}
    if rest.get('ownerUid') != uid or rest.get('active') is not True:
        raise HTTPException(403, 'Denied')
    return ref

@app.get('/v61/owner/{rid}/drivers')
def owner_driver_list(rid: str, authorization: str=Header(default='')):
    ref = owner_driver_ref(rid, authorization)
    counts = {}
    for status in ('ready','delivering','arrived'):
        for snap in ref.collection('orders').where('status','==',status).stream():
            d = snap.to_dict() or {}
            if d.get('driverUid'):
                counts[d['driverUid']] = counts.get(d['driverUid'],0)+1
    result = []
    for snap in ref.collection('drivers').stream():
        d = snap.to_dict() or {}
        seen = d.get('lastSeenAt')
        online = bool(seen and (order_datetime.now(order_timezone.utc)-seen).total_seconds()<60)
        result.append({'uid':snap.id,'name':d.get('name',''),'username':d.get('username',''),'active':d.get('active') is True,'online':online,'pendingReset':bool(d.get('resetRequestedAt')),'orders':counts.get(snap.id,0)})
    return result

@app.post('/v61/owner/{rid}/drivers/{did}')
def owner_driver_manage(rid: str, did: str, body: DriverManage, authorization: str=Header(default='')):
    ref = owner_driver_ref(rid, authorization)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',did):
        raise HTTPException(400,'Invalid driver')
    profile = ref.collection('drivers').document(did)
    d = profile.get().to_dict() or {}
    if not d:
        raise HTTPException(404,'Not found')
    if body.action == 'reset' and body.password:
        auth.update_user(did,password=body.password)
        auth.revoke_refresh_tokens(did)
        profile.update({'mustChangePassword':True,'resetRequestedAt':firestore.DELETE_FIELD})
    elif body.action in ('disable','enable'):
        active = body.action == 'enable'
        if not active:
            for status in ('ready','delivering','arrived'):
                if any(ref.collection('orders').where('status','==',status).where('driverUid','==',did).limit(1).stream()):
                    raise HTTPException(409,'Driver has active orders')
        auth.update_user(did,disabled=not active)
        auth.revoke_refresh_tokens(did)
        profile.update({'active':active})
    else:
        raise HTTPException(400,'Invalid action')
    return {'success':True}

@app.post('/v61/drivers/{rid}/reset-request')
def driver_reset_request(rid: str, body: DriverResetRequest):
    ref = driver_rest(rid)
    username = body.username.strip().lower()
    if re.fullmatch(r'[a-z0-9_]{3,32}',username) and (ref.get().to_dict() or {}).get('active') is True:
        for snap in ref.collection('drivers').where('username','==',username).limit(1).stream():
            d = snap.to_dict() or {}
            if d.get('active') is True and not d.get('resetRequestedAt'):
                snap.reference.update({'resetRequestedAt':firestore.SERVER_TIMESTAMP})
    return {'success':True}
