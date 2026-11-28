import os
import io
import re
import uuid
import requests
import firebase_admin

from PIL import Image, ImageOps
from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import auth, firestore

firebase_admin.initialize_app(
    options={"projectId": "smart-menu-hadbai"}
)

db = firestore.client()
app = FastAPI(title="SMART MENU Images")

Image.MAX_IMAGE_PIXELS = 20000000

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://smart-menu-hadbai.web.app"],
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
