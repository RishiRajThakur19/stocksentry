from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from ..database import get_db
from ..models import Alert, AlertStatusEnum, User, RoleEnum, ItemVariant, InventoryStock, Location
from ..schemas import AlertOut, AlertStatusUpdate
from ..auth import get_current_user, require_manager_or_above
from ..websocket_manager import ws_manager
from ..audit import log_audit
from ..services.email_service import notify_user_email

router = APIRouter(prefix="/api/alerts", tags=["Alerts"])

@router.get("", response_model=List[AlertOut])
def get_alerts(
    status_filter: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    query = db.query(Alert)

    if status_filter:
        query = query.filter(Alert.status == status_filter.upper())

    alerts = query.order_by(Alert.created_at.desc()).all()

    result = []
    for a in alerts:
        variant = db.query(ItemVariant).filter(ItemVariant.variant_id == a.variant_id).first()
        stock = db.query(InventoryStock).filter(
            InventoryStock.variant_id == a.variant_id
        ).first()

        result.append(AlertOut(
            alert_id=a.alert_id,
            variant_id=a.variant_id,
            threshold_at_trigger=a.threshold_at_trigger,
            current_qty_at_trigger=a.current_qty_at_trigger,
            status=a.status,
            created_at=a.created_at,
            variant_name=variant.variant_name if variant else "",
            item_name=variant.item.name if variant and variant.item else "",
            current_quantity=stock.current_quantity if stock else 0
        ))

    return result

@router.put("/{alert_id}/status", response_model=AlertOut)
async def update_alert_status(
    alert_id: int,
    req: AlertStatusUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    alert = db.query(Alert).filter(Alert.alert_id == alert_id).first()
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")

    new_status = req.status.upper()
    if new_status not in [AlertStatusEnum.OPEN.value, AlertStatusEnum.ACKNOWLEDGED.value, AlertStatusEnum.RESOLVED.value]:
        raise HTTPException(status_code=400, detail="Invalid status value")

    alert.status = new_status
    db.commit()
    db.refresh(alert)

    variant = db.query(ItemVariant).filter(ItemVariant.variant_id == alert.variant_id).first()
    stock = db.query(InventoryStock).filter(
        InventoryStock.variant_id == alert.variant_id
    ).first()

    await ws_manager.broadcast({
        "type": "ALERT_STATUS_UPDATED",
        "payload": {
            "alert_id": alert.alert_id,
            "status": alert.status
        }
    })

    return AlertOut(
        alert_id=alert.alert_id,
        variant_id=alert.variant_id,
        threshold_at_trigger=alert.threshold_at_trigger,
        current_qty_at_trigger=alert.current_qty_at_trigger,
        status=alert.status,
        created_at=alert.created_at,
        variant_name=variant.variant_name if variant else "",
        item_name=variant.item.name if variant and variant.item else "",
        current_quantity=stock.current_quantity if stock else 0
    )


class LowStockNotifyPayload(BaseModel):
    variant_id: Optional[int] = None
    location_id: Optional[int] = None
    region_id: Optional[int] = None
    message: Optional[str] = None


@router.post("/notify-low-stock")
async def notify_below_threshold_hubs(
    payload: LowStockNotifyPayload = LowStockNotifyPayload(),
    current_user: User = Depends(require_manager_or_above),
    db: Session = Depends(get_db)
):
    """
    Sends real-time WebSocket + email low-stock alerts to City Managers and Regional Admins
    for below-threshold SKUs/locations.
    """
    open_alerts = db.query(Alert).filter(Alert.status == AlertStatusEnum.OPEN.value)
    if payload.variant_id:
        open_alerts = open_alerts.filter(Alert.variant_id == payload.variant_id)
    alerts_list = open_alerts.all()

    target_users_q = db.query(User).filter(
        User.is_active == 1,
        User.role.in_([RoleEnum.MANAGER.value, RoleEnum.REGIONAL_ADMIN.value, RoleEnum.SUPER_ADMIN.value])
    )
    if payload.location_id:
        target_users_q = target_users_q.filter(
            (User.city_id == payload.location_id) | (User.role.in_([RoleEnum.REGIONAL_ADMIN.value, RoleEnum.SUPER_ADMIN.value]))
        )
    if payload.region_id:
        target_users_q = target_users_q.filter(
            (User.region_id == payload.region_id) | (User.role == RoleEnum.SUPER_ADMIN.value)
        )
    recipients = target_users_q.all()

    summary_text = payload.message or f"{len(alerts_list)} SKU(s) are currently below reorder threshold."
    for u in recipients:
        notify_user_email(
            db,
            u,
            category="low_stock",
            subject="StockSentry Alert: Inventory Below Threshold",
            body=f"Hello {u.name},\n\n{summary_text}\nPlease review Regional Stock Matrix and replenish or transfer stock.\n",
        )

    # Broadcast scoped WebSocket alerts
    if alerts_list:
        for a in alerts_list[:5]:
            var = db.query(ItemVariant).filter(ItemVariant.variant_id == a.variant_id).first()
            st = db.query(InventoryStock).filter(InventoryStock.variant_id == a.variant_id).first()
            await ws_manager.broadcast({
                "type": "LOW_STOCK_ALERT",
                "region_id": payload.region_id,
                "location_id": payload.location_id,
                "payload": {
                    "variant_id": a.variant_id,
                    "item_name": var.item.name if var and var.item else "SKU",
                    "variant_name": var.variant_name if var else "",
                    "current_quantity": st.current_quantity if st else 0,
                    "reorder_threshold": a.threshold_at_trigger,
                },
            })
    else:
        await ws_manager.broadcast({
            "type": "LOW_STOCK_ALERT",
            "region_id": payload.region_id,
            "location_id": payload.location_id,
            "payload": {
                "variant_id": payload.variant_id or 0,
                "item_name": "Regional Hub Stock",
                "variant_name": "Below Threshold",
                "current_quantity": 0,
                "reorder_threshold": 10,
            },
        })

    log_audit(
        db,
        action="LOW_STOCK_NOTIFICATION_SENT",
        details=f"Sent below-threshold alert to {len(recipients)} supervisor(s): {summary_text}",
        user_id=current_user.user_id,
        user_name=current_user.name,
        user_role=current_user.role,
    )
    return {"message": f"Alert dispatched to {len(recipients)} supervisor(s).", "recipients_count": len(recipients)}
