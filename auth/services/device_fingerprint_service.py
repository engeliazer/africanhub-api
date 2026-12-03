from typing import Optional, Dict, Any, List
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from auth.models.models import UserDevice
from auth.models.schemas import UserDeviceCreate
from datetime import datetime


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def extract_device_fields(fingerprint_data: dict) -> dict:
    """
    Fields stored from the client fingerprint object.

    browser_info, os_info, and hardware_info are stored as sent. Missing
    browser and OS strings become "unknown". Missing hardware, canvas, and
    audio become empty objects. A non-object fails when `.get` is called.
    """
    visitor_id = fingerprint_data.get("visitorId")
    if not visitor_id:
        raise ValueError("Visitor ID is required in fingerprint data")

    components = _as_dict(fingerprint_data.get("components"))
    browser_info = _as_dict(
        components.get("browser_info") or fingerprint_data.get("browser_info")
    )
    os_info = _as_dict(components.get("os_info") or fingerprint_data.get("os_info"))
    hardware_info = components.get("hardware_info")
    if hardware_info is None:
        hardware_info = fingerprint_data.get("hardware_info")
    if not isinstance(hardware_info, dict):
        hardware_info = {}

    os_name = os_info.get("name") or "unknown"
    os_version = os_info.get("version") or "unknown"
    if os_name == "MacIntel":
        os_version = f"Macintosh; Intel Mac OS X {os_version}"

    canvas_value = _as_dict(_as_dict(components.get("canvas")).get("value"))
    audio_block = _as_dict(components.get("audio"))

    return {
        "visitor_id": visitor_id,
        "browser_name": browser_info.get("name") or "unknown",
        "browser_version": browser_info.get("version") or "unknown",
        "os_name": os_name,
        "os_version": os_version,
        "hardware_info": hardware_info,
        "security_fingerprints": {
            "canvas": {
                "text": canvas_value.get("text"),
                "geometry": canvas_value.get("geometry"),
                "winding": canvas_value.get("winding"),
            },
            "audio": {
                "value": audio_block.get("value"),
                "duration": audio_block.get("duration"),
            },
        },
    }


def parse_device_fingerprint_from_request(request):
    """
    Read device_fingerprint from a POST JSON body.

    A GET, a query parameter, and form text are ignored. A JSON string is
    returned unchanged so the service fails when it calls `.get` on it.
    """
    if request.method != "POST" or not request.is_json:
        return None
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or "device_fingerprint" not in body:
        return None
    fingerprint = body.get("device_fingerprint")
    if fingerprint is None:
        return None
    return fingerprint


class DeviceFingerprintService:
    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _as_user_id(user_id) -> int:
        return int(user_id)

    @staticmethod
    def _is_truthy_primary(value) -> bool:
        return value is True or value == 1 or value == "1"

    def get_or_create_device(
        self,
        user_id: int,
        fingerprint_data: dict,
        created_by: int,
    ) -> Optional[UserDevice]:
        """
        Get or create a device record for the user.

        Same visitor_id may exist on different users (unique per user_id + visitor_id).
        Refreshing an active row does not change is_primary.
        """
        try:
            user_id = self._as_user_id(user_id)
            created_by = self._as_user_id(created_by)
            fields = extract_device_fields(fingerprint_data)
            visitor_id = fields["visitor_id"]

            device_data = {
                "user_id": user_id,
                "visitor_id": visitor_id,
                "browser_name": fields["browser_name"],
                "browser_version": fields["browser_version"],
                "os_name": fields["os_name"],
                "os_version": fields["os_version"],
                "hardware_info": fields["hardware_info"],
                "security_fingerprints": fields["security_fingerprints"],
                "is_primary": False,
                "last_used": datetime.utcnow(),
                "created_by": created_by,
                "updated_by": created_by,
            }

            existing_device = self.db.query(UserDevice).filter(
                UserDevice.user_id == user_id,
                UserDevice.visitor_id == visitor_id,
                UserDevice.is_active == True
            ).first()

            if existing_device:
                try:
                    existing_device.last_used = datetime.utcnow()
                    existing_device.hardware_info = device_data["hardware_info"]
                    existing_device.security_fingerprints = device_data["security_fingerprints"]
                    existing_device.browser_version = device_data["browser_version"]
                    existing_device.updated_by = created_by
                    self.db.commit()
                    self.db.refresh(existing_device)
                    return existing_device
                except Exception:
                    self.db.rollback()
                    self.db.refresh(existing_device)
                    existing_device.last_used = datetime.utcnow()
                    existing_device.updated_by = created_by
                    self.db.commit()
                    self.db.refresh(existing_device)
                    return existing_device

            existing_devices = self.db.query(UserDevice).filter(
                UserDevice.user_id == user_id,
                UserDevice.is_active == True
            ).with_for_update().all()

            if len(existing_devices) == 0:
                device_data["is_primary"] = True

            try:
                new_device = UserDevice(**device_data)
                self.db.add(new_device)
                self.db.commit()
                self.db.refresh(new_device)
                return new_device
            except IntegrityError:
                self.db.rollback()
                existing_device = self.db.query(UserDevice).filter(
                    UserDevice.user_id == user_id,
                    UserDevice.visitor_id == visitor_id,
                    UserDevice.is_active == True,
                ).first()
                if existing_device:
                    self.db.refresh(existing_device)
                    return existing_device
                raise

        except Exception as e:
            self.db.rollback()
            raise ValueError(f"Failed to get or create device: {str(e)}") from e

    def get_device_access_status(self, user_id: int, visitor_id: str) -> Dict[str, Any]:
        """
        Decide if this browser may access materials and return diagnostics for the UI.
        """
        user_id = self._as_user_id(user_id)
        self.db.expire_all()

        device = self.db.query(UserDevice).filter(
            UserDevice.user_id == user_id,
            UserDevice.visitor_id == visitor_id,
            UserDevice.is_active == True,
        ).first()

        primary = self.db.query(UserDevice).filter(
            UserDevice.user_id == user_id,
            UserDevice.is_active == True,
            UserDevice.is_primary.is_(True),
        ).first()

        authorized = device is not None and self._is_truthy_primary(device.is_primary)

        reason = "authorized"
        if not device:
            reason = "device_not_registered_for_user"
        elif not self._is_truthy_primary(device.is_primary):
            if primary and primary.visitor_id != visitor_id:
                reason = "primary_is_another_device"
            else:
                reason = "device_not_primary"

        return {
            "is_authorized": authorized,
            "reason": reason,
            "request_visitor_id": visitor_id,
            "device_id": device.id if device else None,
            "device_is_primary": self._is_truthy_primary(device.is_primary) if device else False,
            "primary_device_id": primary.id if primary else None,
            "primary_visitor_id": primary.visitor_id if primary else None,
        }

    def check_device_access(self, user_id: int, visitor_id: str) -> bool:
        """True when this visitor_id is the user's primary device."""
        try:
            return self.get_device_access_status(user_id, visitor_id)["is_authorized"]
        except Exception as e:
            self.db.rollback()
            raise ValueError(f"Error checking device access: {str(e)}")

    def get_user_devices(self, user_id: int) -> List[UserDevice]:
        """Get all devices for a user"""
        try:
            devices = self.db.query(UserDevice).filter(
                UserDevice.user_id == user_id,
                UserDevice.is_active == True
            ).order_by(UserDevice.last_used.desc()).all()
            return devices
        except Exception as e:
            self.db.rollback()
            raise ValueError(f"Error getting user devices: {str(e)}")

    def update_device_status(self, device_id: int, is_primary: bool, updated_by: int) -> Optional[UserDevice]:
        """
        Update device primary status atomically to prevent race conditions
        """
        try:
            updated_by = self._as_user_id(updated_by)
            # Lock the device row to prevent concurrent modifications
            device = self.db.query(UserDevice).filter(
                UserDevice.id == device_id,
                UserDevice.is_active == True
            ).with_for_update().first()

            if not device:
                return None

            # If setting as primary, atomically unset all other devices for this user first
            if is_primary:
                # Use a single atomic UPDATE to set all other devices to non-primary
                self.db.query(UserDevice).filter(
                    UserDevice.user_id == device.user_id,
                    UserDevice.is_active == True,
                    UserDevice.id != device_id
                ).update({"is_primary": False}, synchronize_session=False)
                
                # Verify no other device is still primary (double-check with lock)
                other_primary = self.db.query(UserDevice).filter(
                    UserDevice.user_id == device.user_id,
                    UserDevice.is_active == True,
                    UserDevice.is_primary == True,
                    UserDevice.id != device_id
                ).with_for_update().first()
                
                if other_primary:
                    # Another device is still primary, rollback and fail
                    self.db.rollback()
                    raise ValueError("Another device is already primary. Please try again.")

            # Now safely set this device's status
            device.is_primary = is_primary
            device.updated_by = updated_by
            self.db.commit()
            self.db.refresh(device)
            return device
            
        except Exception as e:
            self.db.rollback()
            raise ValueError(f"Failed to update device status: {str(e)}")

    def deactivate_device(self, device_id: int, user_id: int, updated_by: int) -> Optional[UserDevice]:
        """
        Deactivate a device
        """
        device = self.db.query(UserDevice).filter(
            UserDevice.id == device_id,
            UserDevice.user_id == user_id,
            UserDevice.is_active == True
        ).first()

        if not device:
            return None

        device.is_active = False
        device.updated_by = updated_by
        self.db.commit()
        self.db.refresh(device)
        return device 