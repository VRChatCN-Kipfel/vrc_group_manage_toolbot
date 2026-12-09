"""
VRChat API 数据模型
"""

from typing import Optional, List, Any
from datetime import datetime
from dataclasses import dataclass


@dataclass(frozen=True)
class PageView:
    items: tuple
    page: int
    fetched: int
    shown: int
    maybe_next: bool
    scope: str
    reason: str


def page_view(items, page, size, *, local=False, contains="", scope="远端当前页"):
    if type(page) is not int or not 1 <= page <= 10000 or type(size) is not int or not 1 <= size <= 100:
        raise ValueError("分页参数超出范围")
    if not isinstance(contains, str) or len(contains) > 100:
        raise ValueError("筛选值超出范围")
    fetched = len(items)
    if not local and fetched > size:
        return PageView((), page, fetched, 0, False, scope, "protocol_error_partial")
    seen, unique = set(), []
    for item in items:
        identity = getattr(item, "id", None) or getattr(item, "userId", None)
        if not identity:
            raise ValueError("分页响应缺少稳定ID")
        if identity not in seen:
            seen.add(identity)
            unique.append(item)
    current = unique[(page-1)*size:page*size] if local else unique
    shown = [item for item in current if not contains or contains.casefold() in (
        str(getattr(item, "userId", "")) + " " + str(getattr(item, "worldName", "")) + " "
        + str(getattr(item, "worldId", "")) + " " + str(getattr(item, "display_name", ""))).casefold()]
    next_page = page*size < len(unique) if local else fetched == size
    reason = "duplicate_ids_partial" if len(unique) != fetched else ("snapshot_response" if local else "possible_next_page" if next_page else "current_traversal_end")
    return PageView(tuple(shown), page, fetched, len(shown), next_page,
                    "单次响应本地分页" if local else scope , reason)
from pydantic import BaseModel, Field, field_validator, model_validator


class User(BaseModel):
    """用户模型"""
    id: str
    displayName: str
    username: Optional[str] = None
    status: Optional[str] = None
    state: Optional[str] = None
    bio: Optional[str] = None
    bioLinks: Optional[List[str]] = None
    avatarThumbnail: Optional[str] = None
    currentAvatar: Optional[str] = None
    location: Optional[str] = None
    
    class Config:
        extra = "allow"  # 允许额外字段


class Instance(BaseModel):
    """实例模型。

    只声明展示与准入判断真正用到的字段；其余字段仍由 extra="allow" 保留。
    accessType 是 type/groupAccessType/canRequestInvite 折叠后的值
    （public/friends/friendsPlus/group/groupPlus/groupPublic/invite/invitePlus），
    与 groupAccessType（members/plus/public）不是同一层概念，不要互相替代。
    """
    id: str = Field(alias="instanceId")
    worldId: str = Field(default="", alias="world")
    worldName: Optional[str] = None
    region: Optional[str] = None
    location: Optional[str] = None
    userCount: int = Field(default=0, alias="memberCount")
    capacity: Optional[int] = None
    groupId: Optional[str] = None
    groupAccessType: Optional[str] = None
    name: Optional[str] = None
    n_users: Optional[List[dict]] = None
    instanceCreatorDisplayName: Optional[str] = None
    created_at: Optional[datetime] = None
    # ── 展示与准入 ──
    accessType: Optional[str] = None
    # shortName 可空，secureName 必有；短链回退顺序见 instance_link()。
    shortName: Optional[str] = None
    secureName: Optional[str] = None
    active: Optional[bool] = None
    ageGate: Optional[bool] = None
    # 社区规范里 roleRestricted 没有任何 description，且 #307/#323/#324 记录它会
    # 因实例类型不同而不返回、也可能为 null。语义未确认前只保留字段，不用于展示。
    roleRestricted: Optional[bool] = None
    # 限模型性能等级：Good/Medium/Poor/None。在 LimitedInstance 中必返回。
    minimumAvatarPerformance: Optional[str] = None
    queueEnabled: Optional[bool] = None
    queueSize: Optional[int] = None
    hasCapacityForYou: Optional[bool] = None
    full: Optional[bool] = None
    # 保留原始字符串：只用于判断“是否已排定关闭”，不参与时间运算。
    closedAt: Optional[str] = None
    
    @field_validator("n_users", mode="before")
    def normalize_n_users(cls, v):
        if isinstance(v, int):
            return None
        return v
    
    @property
    def full_instance_id(self) -> str:
        return self.id
    
    @property
    def display_count(self) -> str:
        cap = self.capacity or "?"
        return f"{self.userCount}/{cap}"

    @property
    def instance_link(self) -> Optional[str]:
        """实例短链；shortName 可空，回退到必有的 secureName。"""
        token = self.shortName or self.secureName
        return f"https://vrch.at/{token}" if token else None

    @property
    def access_state(self) -> str:
        """单值准入判断；未知一律回落到“未知”，不猜可进。"""
        if self.hasCapacityForYou is True:
            return "可进"
        if self.queueEnabled and self.queueSize:
            return f"排队{self.queueSize}"
        if self.hasCapacityForYou is False or self.full:
            return "已满"
        return "未知"

    @property
    def access_notes(self) -> list:
        """准入限制标签，空列表表示没有已知限制。

        只描述限制，不表达“是否进得去”；后者由 access_state 单独给出。
        """
        notes = []
        if self.ageGate:
            notes.append("18+")
        # "None" 表示不限制，与字段缺失/可空一样都不产出标签。
        if self.minimumAvatarPerformance and self.minimumAvatarPerformance != "None":
            notes.append(f"限模型 {self.minimumAvatarPerformance}")
        if self.closedAt:
            notes.append("已排定关闭")
        if self.active is False:
            notes.append("已关闭")
        return notes
    
    @field_validator("worldId", mode="before")
    def extract_world_id(cls, v):
        if isinstance(v, dict):
            return v.get("id", v.get("worldId", ""))
        return v or ""
    
    @model_validator(mode="before")
    def normalize_world_dict(cls, values):
        world = values.get("world")
        if isinstance(world, dict):
            values["world"] = world.get("id", "")
            if not values.get("worldName") and world.get("name"):
                values["worldName"] = world["name"]
            if not values.get("capacity") and world.get("capacity"):
                values["capacity"] = world["capacity"]
        return values
    
    @field_validator("location", mode="before")
    def extract_location(cls, v):
        if isinstance(v, dict):
            return v.get("location", v.get("instanceId", str(v)))
        return v
    
    class Config:
        extra = "allow"
        populate_by_name = True


class Group(BaseModel):
    """群组模型"""
    id: str
    name: str
    shortCode: Optional[str] = None
    discriminator: Optional[str] = None
    description: Optional[str] = None
    iconUrl: Optional[str] = None
    bannerUrl: Optional[str] = None
    privacy: Optional[str] = None  # public, plus, members, private
    memberCount: Optional[int] = None
    onlineMemberCount: Optional[int] = None
    
    class Config:
        extra = "allow"


class World(BaseModel):
    """世界模型"""
    id: str
    name: str
    authorName: Optional[str] = None
    authorId: Optional[str] = None
    capacity: Optional[int] = None
    recommendedCapacity: Optional[int] = None
    description: Optional[str] = None
    imageUrl: Optional[str] = None
    thumbnailImageUrl: Optional[str] = None
    tags: Optional[List[str]] = []
    
    class Config:
        extra = "allow"


class GroupMember(BaseModel):
    id: str
    groupId: str
    userId: str
    roleIds: List[str] = []
    isRepresenting: bool = False
    joinedAt: Optional[str] = None
    # 封禁名单/邀请列表/入群申请都复用本模型；状态决定该条属于哪一份名单。
    membershipStatus: Optional[str] = None  # banned/invited/member/requested/userblocked/inactive
    user: Optional[dict] = None

    class Config:
        extra = "allow"

    @property
    def display_name(self) -> Optional[str]:
        """群成员列表接口才带 user.displayName；单查用户时不保证有。"""
        user = self.user if isinstance(self.user, dict) else None
        name = user.get("displayName") if user else None
        return name if isinstance(name, str) and name else None


class GroupRole(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    selfAssignable: bool = False
    isManagement: bool = False
    permissions: List[str] = []

    class Config:
        extra = "allow"


class Announcement(BaseModel):
    id: str
    title: str
    text: str
    createdAt: Optional[str] = None

    class Config:
        extra = "allow"


class InstanceShortName(BaseModel):
    """GET /instances/{worldId}:{instanceId}/shortName 的响应。

    shortName 可空而 secureName 必有，与 Instance 里两个字段的关系一致。
    """
    secureName: str
    shortName: Optional[str] = None

    @property
    def token(self) -> str:
        return self.shortName or self.secureName

    @property
    def link(self) -> str:
        return f"https://vrch.at/{self.token}"


class GroupPost(BaseModel):
    """群帖。id 是 NotificationID，编辑与删除都用它，与群公告的 announcement 是两套。"""
    id: str
    groupId: str
    title: str = ""
    text: str = ""
    visibility: Optional[str] = None  # group | public
    roleIds: List[str] = []
    authorId: Optional[str] = None
    editorId: Optional[str] = None
    imageId: Optional[str] = None
    imageUrl: Optional[str] = None
    createdAt: Optional[str] = None
    updatedAt: Optional[str] = None

    class Config:
        extra = "allow"


class GroupAnnouncement(BaseModel):
    """群公告。

    规范说明公告本身就以群帖形式存储，字段与 GroupPost 高度重叠；但 id 是
    gpos_ 前缀，与群帖的 not_ 不是同一套。没有公告时接口返回**空对象**而非
    404，因此除 id 外全部可空。
    """
    id: Optional[str] = None
    groupId: Optional[str] = None
    title: Optional[str] = None
    text: Optional[str] = None
    visibility: Optional[str] = None
    roleIds: List[str] = []
    authorId: Optional[str] = None
    editorId: Optional[str] = None
    imageId: Optional[str] = None
    imageUrl: Optional[str] = None
    createdAt: Optional[str] = None
    updatedAt: Optional[str] = None

    class Config:
        extra = "allow"

    @property
    def is_empty(self) -> bool:
        return not self.id and not self.title and not self.text


class CalendarEvent(BaseModel):
    """群活动。

    列表与单查共用同一 schema；id 是 cal_ 前缀。startsAt/endsAt 为 ISO8601。
    """
    id: str
    title: str = ""
    description: Optional[str] = None
    category: Optional[str] = None          # arts/dance/music/... 共 13 类
    accessType: Optional[str] = None        # group | public
    startsAt: Optional[str] = None
    endsAt: Optional[str] = None
    isDraft: Optional[bool] = None
    featured: Optional[bool] = None
    roleIds: List[str] = []
    languages: List[str] = []
    platforms: List[str] = []
    tags: List[str] = []
    imageUrl: Optional[str] = None
    ownerId: Optional[str] = None
    interestedUserCount: Optional[int] = None
    linkedInstanceCount: Optional[int] = None
    occurrenceKind: Optional[str] = None    # single | series | occurrence
    usesInstanceOverflow: Optional[bool] = None
    closeInstanceAfterEndMinutes: Optional[int] = None
    hostEarlyJoinMinutes: Optional[int] = None
    guestEarlyJoinMinutes: Optional[int] = None
    createdAt: Optional[str] = None
    updatedAt: Optional[str] = None

    class Config:
        extra = "allow"


class JoinRequest(BaseModel):
    userId: str
    created_at: Optional[str] = None

    class Config:
        extra = "allow"


class AuditLogEntry(BaseModel):
    id: str
    created_at: Optional[str] = None
    description: Optional[str] = None
    actorId: Optional[str] = None
    targetId: Optional[str] = None

    class Config:
        extra = "allow"
