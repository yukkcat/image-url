"""
PicGate Image Serving Router
Serves images from local cache or R2 fallback.

Phase D: Now supports R2 download when local file is missing.
"""

import logging
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from uuid import UUID

from app.db import get_db
from app.models import Image
from app.config import IMAGES_DIR, IMAGE_CACHE_MAX_AGE
from app.services.url_builder import resolve_image_extension

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Images"])


EXTENSION_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def split_image_id(image_id: str) -> tuple[str, str | None]:
    """Accept both /images/{uuid} and /images/{uuid}.{ext}."""
    image_id = image_id.strip()
    if "." not in image_id:
        return image_id, None

    base, suffix = image_id.rsplit(".", 1)
    ext = f".{suffix.lower()}"
    if ext in EXTENSION_CONTENT_TYPES:
        return base, ext

    return image_id, None


def normalize_image_id(image_id: str) -> str:
    return split_image_id(image_id)[0]


def is_uuid_like(image_id: str) -> bool:
    try:
        return str(UUID(image_id)) == image_id.lower()
    except ValueError:
        return False


def image_cache_headers() -> dict[str, str]:
    return {
        "Cache-Control": f"public, max-age={IMAGE_CACHE_MAX_AGE}, immutable"
    }


def image_filename(image: Image) -> str:
    ext = resolve_image_extension(
        content_type=image.content_type,
        local_path=image.local_path
    )
    return f"{image.image_id}{ext}"


def fast_local_response(image_id: str, ext: str | None):
    """Serve new extension-based image URLs without a database lookup."""
    if not ext or not is_uuid_like(image_id):
        return None

    local_file = IMAGES_DIR / f"{image_id}{ext}"
    if not local_file.exists() or not local_file.is_file():
        return None

    return FileResponse(
        path=str(local_file),
        media_type=EXTENSION_CONTENT_TYPES.get(ext, "image/png"),
        filename=f"{image_id}{ext}",
        headers=image_cache_headers()
    )


@router.get("/images/{image_id}")
async def get_image(
    image_id: str,
    db: AsyncSession = Depends(get_db)
):
    """
    Serve an image by its ID.
    
    Priority:
    1. Serve from local cache if available
    2. Download from R2 if local cache missing
    3. Return 404 if not found anywhere
    
    Image reads avoid per-request database writes so public URLs can handle
    high read concurrency with less lock contention.
    """
    image_id, requested_ext = split_image_id(image_id)

    local_response = fast_local_response(image_id, requested_ext)
    if local_response:
        return local_response

    # Look up image in database
    result = await db.execute(
        select(Image).where(Image.image_id == image_id)
    )
    image = result.scalar_one_or_none()
    
    if not image:
        raise HTTPException(status_code=404, detail="Image not found")
    
    # Check local cache
    if image.has_local_copy and image.local_path:
        local_file = IMAGES_DIR / image.local_path
        if local_file.exists():
            return FileResponse(
                path=str(local_file),
                media_type=image.content_type or "image/png",
                filename=image_filename(image),
                headers=image_cache_headers()
            )
        else:
            # File missing but marked as local - update database
            image.has_local_copy = False
            await db.commit()
    
    # R2 fallback - download from R2 if available
    if image.has_r2_copy:
        logger.info(f"Image {image_id} missing locally, attempting R2 download")
        
        try:
            from app.services.cleanup import download_from_r2
            
            image_bytes = await download_from_r2(db, image_id)
            
            if image_bytes:
                # Successfully downloaded and saved locally
                # Now serve from local file
                local_file = IMAGES_DIR / (image.local_path or f"{image_id}.png")
                if local_file.exists():
                    return FileResponse(
                        path=str(local_file),
                        media_type=image.content_type or "image/png",
                        filename=image_filename(image),
                        headers=image_cache_headers()
                    )
                else:
                    # Return bytes directly if file save failed
                    return Response(
                        content=image_bytes,
                        media_type=image.content_type or "image/png",
                        headers={
                            "Cache-Control": f"public, max-age={IMAGE_CACHE_MAX_AGE}, immutable",
                            "Content-Disposition": f'inline; filename="{image_filename(image)}"'
                        }
                    )
            else:
                logger.error(f"Failed to download {image_id} from R2")
                raise HTTPException(
                    status_code=503,
                    detail="Failed to retrieve image from cloud storage"
                )
                
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"R2 download error for {image_id}: {e}")
            raise HTTPException(
                status_code=503,
                detail="Error retrieving image from cloud storage"
            )
    
    raise HTTPException(status_code=404, detail="Image file not available")


@router.get("/images/{image_id}/thumbnail")
async def get_thumbnail(
    image_id: str,
    db: AsyncSession = Depends(get_db)
):
    """
    Serve a thumbnail for an image.
    
    This endpoint:
    1. Returns the thumbnail if available
    2. Generates thumbnail on-the-fly if local image exists
    3. Returns 404 if no thumbnail can be provided
    
    IMPORTANT: This endpoint does NOT trigger R2 downloads.
    Thumbnails are always local-only to save bandwidth.
    """
    from app.services.image_store import ImageStore
    from app.config import THUMBNAILS_DIR

    image_id = normalize_image_id(image_id)
    
    image_store = ImageStore(db)
    
    # Try to get or generate thumbnail
    thumb_path = await image_store.ensure_thumbnail(image_id)
    
    if thumb_path and thumb_path.exists():
        return FileResponse(
            path=str(thumb_path),
            media_type="image/jpeg",
            filename=f"{image_id}_thumb.jpg",
            headers={
                "Cache-Control": "public, max-age=86400"  # Cache for 1 day
            }
        )
    
    # No thumbnail available - return a placeholder SVG
    placeholder_svg = '''<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200" viewBox="0 0 200 200">
        <rect width="200" height="200" fill="#f0f0f0"/>
        <text x="100" y="100" text-anchor="middle" dominant-baseline="middle" font-size="48" fill="#ccc">🖼️</text>
        <text x="100" y="140" text-anchor="middle" font-size="12" fill="#999">R2 Only</text>
    </svg>'''
    
    return Response(
        content=placeholder_svg,
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "public, max-age=3600"  # Cache placeholder for 1 hour
        }
    )
