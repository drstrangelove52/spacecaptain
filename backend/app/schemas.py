from datetime import datetime, date
from pydantic import BaseModel, EmailStr, field_validator, Field, model_validator
from typing import Optional
from app.models import UserRole, MachineStatus, PlugType, LogType, BatteryStatus


# ── Auth ──────────────────────────────────────────────────
class LoginRequest(BaseModel):
    email: str
    password: str

class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"

class TokenData(BaseModel):
    user_id: int
    role: UserRole


# ── User / Lab Manager ────────────────────────────────────
class UserBase(BaseModel):
    name: str
    email: str
    role: UserRole = UserRole.manager
    phone: Optional[str] = None
    area: Optional[str] = None
    theme_preference: Optional[str] = None

class UserCreate(UserBase):
    password: str

class UserUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    area: Optional[str] = None
    role: Optional[UserRole] = None
    password: Optional[str] = None
    is_active: Optional[bool] = None
    theme_preference: Optional[str] = None

class UserOut(UserBase):
    id: int
    is_active: bool
    has_login_token: bool = False
    created_at: datetime
    # Included for validation only — never serialized
    login_token: Optional[str] = Field(default=None, exclude=True)

    @model_validator(mode='after')
    def compute_has_login_token(self) -> 'UserOut':
        self.has_login_token = self.login_token is not None
        return self

    class Config:
        from_attributes = True


# ── Guest ─────────────────────────────────────────────────
class GuestBase(BaseModel):
    name: str
    username: str
    email: Optional[str] = None
    phone: Optional[str] = None
    note: Optional[str] = None

class GuestCreate(GuestBase):
    password: str  # Pflichtfeld beim Erstellen

class GuestUpdate(BaseModel):
    name: Optional[str] = None
    username: Optional[str] = None
    email: Optional[str] = None
    password: Optional[str] = None  # Leer = nicht ändern
    phone: Optional[str] = None
    note: Optional[str] = None
    is_active: Optional[bool] = None

class GuestRegister(BaseModel):
    name: str
    username: str
    password: str
    email: Optional[str] = None
    phone: Optional[str] = None

class GuestOut(GuestBase):
    id: int
    is_active: bool
    pending_approval: bool = False
    created_at: datetime
    permission_count: int = 0
    username: str = ""
    has_login_token: bool = False
    ntfy_topic: Optional[str] = None
    # Included for validation only — never serialized
    login_token: Optional[str] = Field(default=None, exclude=True)

    @model_validator(mode='after')
    def compute_has_login_token(self) -> 'GuestOut':
        self.has_login_token = self.login_token is not None
        return self

    class Config:
        from_attributes = True


# ── Machine ───────────────────────────────────────────────
class MachineBase(BaseModel):
    name: str
    category: str = "Sonstiges"
    manufacturer: Optional[str] = None
    model: Optional[str] = None
    serial_number: Optional[str] = None
    location: Optional[str] = None
    status: MachineStatus = MachineStatus.online
    plug_type: PlugType = PlugType.none
    plug_ip: Optional[str] = None
    plug_extra: Optional[str] = None
    plug_token: Optional[str] = None
    idle_power_w: Optional[float] = None
    idle_timeout_min: Optional[int] = None
    plug_poll_interval_sec: Optional[int] = 60
    training_required: bool = True
    comment: Optional[str] = None
    safety_notes: Optional[str] = None
    doc_url: Optional[str] = None
    force_off_on_close: bool = False
    purchase_date: Optional[date] = None
    value_new: Optional[float] = None
    owner_id: Optional[int] = None
    group_id: Optional[int] = None

class MachineCreate(MachineBase):
    pass

class MachineUpdate(BaseModel):
    name: Optional[str] = None
    category: Optional[str] = None
    manufacturer: Optional[str] = None
    model: Optional[str] = None
    serial_number: Optional[str] = None
    location: Optional[str] = None
    status: Optional[MachineStatus] = None
    plug_type: Optional[PlugType] = None
    plug_ip: Optional[str] = None
    plug_extra: Optional[str] = None
    plug_token: Optional[str] = None
    idle_power_w: Optional[float] = None
    idle_timeout_min: Optional[int] = None
    plug_poll_interval_sec: Optional[int] = None
    training_required: Optional[bool] = None
    comment: Optional[str] = None
    safety_notes: Optional[str] = None
    doc_url: Optional[str] = None
    force_off_on_close: Optional[bool] = None
    purchase_date: Optional[date] = None
    value_new: Optional[float] = None
    owner_id: Optional[int] = None
    group_id: Optional[int] = None
    status_reason: Optional[str] = None  # Pflicht, wenn sich der Status ändert; steht nur im Log

class MachineOut(MachineBase):
    id: int
    qr_token: str
    created_at: datetime
    user_count: int = 0
    current_guest_id: Optional[int] = None
    session_manager_id: Optional[int] = None
    session_started_at: Optional[datetime] = None
    plug_id: Optional[int] = None
    plugs: list = []  # [{id, name, plug_ip, plug_type}, ...] — sortiert nach sort_order
    owner_name: Optional[str] = None

    class Config:
        from_attributes = True


# ── Permissions ───────────────────────────────────────────
class PermissionOut(BaseModel):
    id: int
    guest_id: int
    machine_id: int
    granted_by: Optional[int]
    granted_at: datetime
    is_blocked: bool = False

    class Config:
        from_attributes = True


class AccessPayload(BaseModel):
    """Zugang mehrerer Gäste zu mehreren Maschinen auf einmal setzen."""
    guest_ids: list[int]
    machine_ids: list[int]
    access: bool
    comment: Optional[str] = None


# ── QR / Plug ─────────────────────────────────────────────
class PlugActionRequest(BaseModel):
    machine_id: int
    action: str  # "on" | "off"

class PlugActionResult(BaseModel):
    success: bool
    message: str
    machine_id: int
    action: str


# ── Log ───────────────────────────────────────────────────
class LogOut(BaseModel):
    id: int
    type: LogType
    guest_id: Optional[int]
    machine_id: Optional[int]
    user_id: Optional[int]
    message: str
    meta: Optional[dict]
    created_at: datetime
    guest_name: Optional[str] = None
    machine_name: Optional[str] = None
    user_name: Optional[str] = None

    class Config:
        from_attributes = True


# ── Machine Categories ────────────────────────────────────
class MachineCategoryOut(BaseModel):
    id: int
    name: str
    icon: str
    sort_order: int

    class Config:
        from_attributes = True

class MachineCategoryCreate(BaseModel):
    name: str
    icon: str = "🔧"
    sort_order: int = 0

class MachineCategoryUpdate(BaseModel):
    name: Optional[str] = None
    icon: Optional[str] = None
    sort_order: Optional[int] = None


# ── Machine Locations ─────────────────────────────────────
class MachineLocationOut(BaseModel):
    id: int
    name: str
    sort_order: int
    code: Optional[str] = None      # Inventar-Modul: Kürzel des Bereichs
    color: Optional[str] = None

    class Config:
        from_attributes = True

class MachineLocationCreate(BaseModel):
    name: str
    sort_order: int = 0
    code: Optional[str] = None
    color: Optional[str] = None

class MachineLocationUpdate(BaseModel):
    name: Optional[str] = None
    sort_order: Optional[int] = None
    code: Optional[str] = None
    color: Optional[str] = None


# ── Machine Owners ────────────────────────────────────────
class MachineOwnerOut(BaseModel):
    id: int
    name: str
    sort_order: int

    class Config:
        from_attributes = True

class MachineOwnerCreate(BaseModel):
    name: str
    sort_order: int = 0

class MachineOwnerUpdate(BaseModel):
    name: Optional[str] = None
    sort_order: Optional[int] = None


# ── Machine Groups ────────────────────────────────────────
class MachineGroupOut(BaseModel):
    id: int
    name: str

    class Config:
        from_attributes = True

class MachineGroupCreate(BaseModel):
    name: str
    machine_ids: list[int] = []

class MachineGroupUpdate(BaseModel):
    name: Optional[str] = None
    machine_ids: Optional[list[int]] = None


# ── Batteries ─────────────────────────────────────────────
class BatteryBase(BaseModel):
    name: Optional[str] = None
    manufacturer: Optional[str] = None
    model: Optional[str] = None
    serial_number: Optional[str] = None
    purchase_date: Optional[date] = None
    value_new: Optional[float] = None
    status: BatteryStatus = BatteryStatus.aktiv
    comment: Optional[str] = None
    position_id: Optional[int] = None        # Platz im Inventar

class BatteryCreate(BatteryBase):
    pass

class BatteryUpdate(BaseModel):
    name: Optional[str] = None
    manufacturer: Optional[str] = None
    model: Optional[str] = None
    serial_number: Optional[str] = None
    purchase_date: Optional[date] = None
    value_new: Optional[float] = None
    status: Optional[BatteryStatus] = None
    comment: Optional[str] = None
    position_id: Optional[int] = None        # null = Platz entfernen

class BatteryOut(BatteryBase):
    id: int
    created_at: datetime
    position: Optional[dict] = None          # Code und Pfad des Platzes (services/inventory.py describe())

    class Config:
        from_attributes = True


# ── Plug Pool ─────────────────────────────────────────────
class PlugCreate(BaseModel):
    name: str
    plug_type: str
    plug_ip: str
    plug_token: Optional[str] = None
    mac: Optional[str] = None
    notes: Optional[str] = None

class PlugUpdate(BaseModel):
    name: Optional[str] = None
    plug_type: Optional[str] = None
    plug_ip: Optional[str] = None
    plug_token: Optional[str] = None
    mac: Optional[str] = None
    notes: Optional[str] = None

class PlugOut(BaseModel):
    id: int
    name: str
    plug_type: str
    plug_ip: str
    plug_token: Optional[str] = None
    mac: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime
    machines: list = []  # [{id, name}, ...]

    class Config:
        from_attributes = True


# ── Automationen ──────────────────────────────────────────
class AutomationCreate(BaseModel):
    source_machine_id: int
    target_machine_id: int
    on_threshold_w:    float
    off_threshold_w:   float
    off_delay_sec:     int = 30
    enabled:           bool = True

class AutomationUpdate(BaseModel):
    on_threshold_w:  Optional[float] = None
    off_threshold_w: Optional[float] = None
    off_delay_sec:   Optional[int]   = None
    enabled:         Optional[bool]  = None

class AutomationOut(BaseModel):
    id:                int
    source_machine_id: int
    target_machine_id: int
    source_machine_name: str = ""
    target_machine_name: str = ""
    on_threshold_w:    float
    off_threshold_w:   float
    off_delay_sec:     int
    enabled:           bool
    created_at:        datetime

    class Config:
        from_attributes = True


# ── Dashboard ─────────────────────────────────────────────
class DashboardStats(BaseModel):
    total_guests: int
    active_guests: int
    total_machines: int
    online_machines: int
    total_managers: int
    total_permissions: int
