"""测试辅助：给测试连接加上显式来源授权（Packet 4 之后连接只能通过 grant 访问）"""
from app.models.security_domain import DEFAULT_SECURITY_DOMAIN_ID
from app.models.v2.source_access import SourceAccessGrant


def grant_connection_to_role(db, connection_id: str, role: str, capabilities=("read", "manage")) -> None:
    """把连接放进默认安全域，并给该角色的同域用户授予能力；调用方负责 commit"""
    from app.models.v2.connection import Connection

    db.flush()
    db.get(Connection, connection_id).security_domain_id = DEFAULT_SECURITY_DOMAIN_ID
    db.add(SourceAccessGrant(
        connection_id=connection_id, subject_role=role, security_domain_id=DEFAULT_SECURITY_DOMAIN_ID,
        capabilities=list(capabilities), created_by="test", slot_key=f"c:{connection_id}:r:{role}",
    ))


def grant_dataset_to_roles(db, dataset_id: str, *roles: str) -> None:
    """把无连接的数据集设为默认域内 restricted，并给这些角色授予能力上限内的能力；调用方负责 commit"""
    from app.models.v2.dataset import Dataset

    db.flush()
    dataset = db.get(Dataset, dataset_id)
    dataset.security_domain_id = DEFAULT_SECURITY_DOMAIN_ID
    dataset.access_mode = "restricted"
    for role in roles:
        db.add(SourceAccessGrant(
            dataset_id=dataset_id, subject_role=role, security_domain_id=DEFAULT_SECURITY_DOMAIN_ID,
            capabilities=["read"] if role == "viewer" else ["read", "manage"], created_by="test",
            slot_key=f"d:{dataset_id}:r:{role}",
        ))
