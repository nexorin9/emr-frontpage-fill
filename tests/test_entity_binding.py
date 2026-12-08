"""实体绑定与歧义拒绝（住院号 ↔ 病案号）的验收用例。

本任务锁住六条不变量：

1. **绑定一次落库一次**：首次绑定写进本机绑定库，之后再来的同住院号复用这条绑定。
2. **同一住院号两份病历包 → 拒判**：不自动合并、不自动取其一，歧义清单列��
   两份来源与差异字段。
3. **同名不同住院号 → 拒判**：同名不是同一个人的证据，不按姓名合并。
4. **病案号对不上 → 拒判**：同一住院号对应两个病案号，或病案号已被别的住院号占用。
5. **拒判要落到能查的地方**：歧义进待人工处理清单（落库），拒判原因写进整单记录，
   整单状态**不推进**。
6. **住院号缺失 → 显式报错**：没有主键不猜。

歧义清单必须带**候选住院号**与**来源文件路径** —— 信息科照着这两样就能定位到
是哪一份投递包重了、哪两个住院号撞了名。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from frontpage_fill.adapters.file_drop import load_case_pack
from frontpage_fill.errors import (
    EntityAmbiguityError,
    EntityIdentityMissingError,
    ErrorCode,
)
from frontpage_fill.models import OrderState
from frontpage_fill.state import OrderStateMachine
from frontpage_fill.state.entity_binding import (
    AmbiguityKind,
    BindingCandidate,
    BindingStatus,
    EntityBindingService,
    EntityBindingStore,
    candidates_from_package,
)

INPATIENT_NO = "住院号示例-001"
CASE_NO = "病案号示例-001"
PATIENT_NAME = "示例患者甲"


# —— 夹具：真文件病历包 ——


def write_case_pack(
    root: Path,
    *,
    inpatient_no: str = INPATIENT_NO,
    case_no: str = CASE_NO,
    name: str = PATIENT_NAME,
    admission: str = "2026-03-02 09:20",
    discharge: str = "2026-03-08 11:05",
    dept: str = "普外科",
) -> Path:
    """写一份真实形态的住院病历包目录（住院登记 CSV）。"""
    root.mkdir(parents=True, exist_ok=True)
    (root / "住院登记.csv").write_text(
        "住院号,病案号,姓名,性别,年龄,入院时间,出院时间,科室\n"
        f"{inpatient_no},{case_no},{name},男,46,{admission},{discharge},{dept}\n",
        encoding="utf-8",
    )
    return root


def candidate_from_pack(root: Path, *, source_kind: str = "file_drop") -> BindingCandidate:
    """从真实病历包目录取身份候选（走真实 file_drop 适配层）。"""
    package = load_case_pack(root)
    candidates = candidates_from_package(package, source_path=str(root), source_kind=source_kind)
    assert candidates, "病历包里应有住院登记身份信息"
    return candidates[0]


@pytest.fixture()
def store(tmp_path) -> EntityBindingStore:
    return EntityBindingStore(tmp_path / "frontpage.sqlite3")


@pytest.fixture()
def service(store) -> EntityBindingService:
    return EntityBindingService(store)


# —— ① 正常绑定落库 ——


def test_first_binding_is_persisted(service, store, tmp_path):
    """首次绑定落库：住院号 ↔ 病案号 写进本机绑定库。"""
    pack = write_case_pack(tmp_path / "pack_a")
    candidate = candidate_from_pack(pack)

    outcome = service.bind([candidate])

    assert outcome.status is BindingStatus.BOUND
    assert outcome.ambiguities == []
    assert len(outcome.records) == 1
    record = outcome.records[0]
    assert record.inpatient_no == INPATIENT_NO
    assert record.case_no == CASE_NO
    assert record.patient_name == PATIENT_NAME
    assert record.source_ref == str(pack)

    # 落库：换一个新的 store 实例（相当于编码员重启软件）仍能查到
    reopened = EntityBindingStore(store.db_path)
    saved = reopened.get(INPATIENT_NO)
    assert saved is not None
    assert saved.case_no == CASE_NO
    assert saved.bound_at


def test_rebinding_same_case_reuses_first_binding(service, store, tmp_path):
    """同一住院号再次投递且病案号一致：复用首次绑定，不产生第二条记录。"""
    pack = write_case_pack(tmp_path / "pack_a")
    service.bind([candidate_from_pack(pack)])
    service.bind([candidate_from_pack(pack)])

    assert store.count_bindings() == 1


def test_same_source_read_twice_is_not_ambiguity(service, tmp_path):
    """同一份来源被重复读到（同一路径同一内容）：折叠为一条，不算歧义。"""
    pack = write_case_pack(tmp_path / "pack_a")
    candidate = candidate_from_pack(pack)

    outcome = service.bind([candidate, candidate])

    assert outcome.status is BindingStatus.BOUND
    assert outcome.ambiguities == []


def test_cross_source_agreement_is_not_ambiguity(service, tmp_path):
    """文件投递与 HIS 只读视图互相印证且口径一致：合并不拒判。"""
    pack = write_case_pack(tmp_path / "pack_a")
    file_candidate = candidate_from_pack(pack, source_kind="file_drop")
    his_candidate = BindingCandidate(
        inpatient_no=file_candidate.inpatient_no,
        case_no=file_candidate.case_no,
        patient_name=file_candidate.patient_name,
        source_kind="his_view",
        source_ref="HIS 只读视图 V_REGISTRATION",
        fields={"住院号": file_candidate.inpatient_no, "病案号": file_candidate.case_no},
    )

    outcome = service.bind([file_candidate, his_candidate])

    assert outcome.status is BindingStatus.BOUND
    assert outcome.ambiguities == []


# —— ② 同一住院号出现在两份病历包 → 拒判 ——


def test_duplicate_inpatient_no_in_two_case_packs_is_rejected(service, store, tmp_path):
    """同一住院号出现在两份病历包：拒判，列出两份来源与差异字段，不自动合并。"""
    pack_a = write_case_pack(tmp_path / "pack_a", discharge="2026-03-08 11:05", dept="普外科")
    pack_b = write_case_pack(tmp_path / "pack_b", discharge="2026-03-09 16:40", dept="急诊外科")

    with pytest.raises(EntityAmbiguityError) as excinfo:
        service.bind([candidate_from_pack(pack_a), candidate_from_pack(pack_b)])

    error = excinfo.value
    assert error.code is ErrorCode.ENTITY_DUPLICATE_INPATIENT
    assert error.code.value == "E1301"

    items = error.ambiguities
    assert len(items) == 1
    item = items[0]
    assert item.kind is AmbiguityKind.DUPLICATE_INPATIENT_NO
    # 候选住院号
    assert item.candidate_inpatient_nos == [INPATIENT_NO]
    # 来源文件路径：两份都列出，路径是真的
    assert set(item.source_paths) == {str(pack_a), str(pack_b)}
    for path in item.source_paths:
        assert Path(path).exists()
    # 差异字段：出院时间与科室对不上
    assert "出院时间" in item.diff_fields
    assert "科室" in item.diff_fields

    # 未出现自动合并行为：一条绑定都没落
    assert store.count_bindings() == 0
    assert store.get(INPATIENT_NO) is None


# —— ③ 同名不同住院号 → 拒判 ——


def test_same_name_different_inpatient_no_is_rejected(service, store, tmp_path):
    """同名不同住院号：拒判，不按姓名合并。"""
    pack_a = write_case_pack(
        tmp_path / "pack_a", inpatient_no="住院号示例-101", case_no="病案号示例-101", name="示例患者乙"
    )
    pack_b = write_case_pack(
        tmp_path / "pack_b", inpatient_no="住院号示例-202", case_no="病案号示例-202", name="示例患者乙"
    )

    with pytest.raises(EntityAmbiguityError) as excinfo:
        service.bind([candidate_from_pack(pack_a), candidate_from_pack(pack_b)])

    error = excinfo.value
    assert error.code is ErrorCode.ENTITY_SAME_NAME_DIFFERENT_INPATIENT
    assert error.code.value == "E1302"

    item = error.ambiguities[0]
    assert item.kind is AmbiguityKind.SAME_NAME_DIFFERENT_INPATIENT_NO
    assert item.candidate_inpatient_nos == ["住院号示例-101", "住院号示例-202"]
    assert set(item.source_paths) == {str(pack_a), str(pack_b)}
    assert item.detail["patient_name"] == "示例患者乙"

    # 未按姓名合并：两个住院号各自独立，谁也没被并进另一条记录
    assert store.count_bindings() == 0
    assert store.get("住院号示例-101") is None
    assert store.get("住院号示例-202") is None
    # 被拒的住院号清单同时点名两个号，方便人工逐个核对
    assert error.blocked_inpatient_nos == ["住院号示例-101", "住院号示例-202"]


# —— ④ 病案号对不上 → 拒判 ——


def test_same_inpatient_no_two_case_numbers_is_rejected(service, store, tmp_path):
    """同一住院号在两份来源里对应两个病案号：拒判，不替人挑一个。"""
    pack_a = write_case_pack(tmp_path / "pack_a", case_no="病案号示例-301")
    pack_b = write_case_pack(tmp_path / "pack_b", case_no="病案号示例-302")

    with pytest.raises(EntityAmbiguityError) as excinfo:
        service.bind([candidate_from_pack(pack_a), candidate_from_pack(pack_b)])

    error = excinfo.value
    assert error.code is ErrorCode.ENTITY_CASE_NO_CONFLICT
    assert error.code.value == "E1303"

    item = error.ambiguities[0]
    assert item.kind is AmbiguityKind.CASE_NO_CONFLICT
    assert item.candidate_inpatient_nos == [INPATIENT_NO]
    assert set(item.source_paths) == {str(pack_a), str(pack_b)}
    assert set(item.detail["case_nos"]) == {"病案号示例-301", "病案号示例-302"}
    assert store.count_bindings() == 0


def test_case_no_already_bound_to_another_inpatient_no_is_rejected(service, store, tmp_path):
    """病案号已被别的住院号占用：拒判。"""
    pack_a = write_case_pack(tmp_path / "pack_a", inpatient_no="住院号示例-401", case_no=CASE_NO)
    service.bind([candidate_from_pack(pack_a)])

    pack_b = write_case_pack(tmp_path / "pack_b", inpatient_no="住院号示例-402", case_no=CASE_NO)

    with pytest.raises(EntityAmbiguityError) as excinfo:
        service.bind([candidate_from_pack(pack_b)])

    error = excinfo.value
    assert error.code is ErrorCode.ENTITY_CASE_NO_CONFLICT
    item = error.ambiguities[0]
    assert set(item.candidate_inpatient_nos) == {"住院号示例-401", "住院号示例-402"}
    assert item.detail["bound_inpatient_no"] == "住院号示例-401"
    assert item.detail["incoming_inpatient_no"] == "住院号示例-402"
    # 原绑定不受影响：新来源不覆盖、不合并
    assert store.get("住院号示例-401").case_no == CASE_NO
    assert store.get("住院号示例-402") is None


def test_new_case_no_for_already_bound_inpatient_no_is_rejected(service, store, tmp_path):
    """已绑定住院号再来一个不同病案号：拒判，保留首次绑定。"""
    pack_a = write_case_pack(tmp_path / "pack_a", case_no="病案号示例-501")
    service.bind([candidate_from_pack(pack_a)])

    pack_b = write_case_pack(tmp_path / "pack_b", case_no="病案号示例-502")

    with pytest.raises(EntityAmbiguityError) as excinfo:
        service.bind([candidate_from_pack(pack_b)])

    item = excinfo.value.ambiguities[0]
    assert item.detail["bound_case_no"] == "病案号示例-501"
    assert item.detail["incoming_case_nos"] == ["病案号示例-502"]
    assert store.get(INPATIENT_NO).case_no == "病案号示例-501"


# —— ⑤ 拒判落到整单态与待人工处理清单 ——


def test_rejection_writes_order_state_without_advancing_it(service, tmp_path):
    """拒判结果写进整单记录，整单状态不推进（不得显示成已在处理）。"""
    pack_a = write_case_pack(tmp_path / "pack_a")
    pack_b = write_case_pack(tmp_path / "pack_b", discharge="2026-03-09 16:40")
    order = OrderStateMachine(inpatient_no=INPATIENT_NO)

    with pytest.raises(EntityAmbiguityError):
        service.bind([candidate_from_pack(pack_a), candidate_from_pack(pack_b)], order=order)

    assert order.state is OrderState.RECEIVED  # 状态未被误推进
    assert order.record.error_code == "E1301"
    assert INPATIENT_NO in order.record.note
    assert order.history, "拒判要留一行痕"
    last = order.history[-1]
    assert last.from_state == "received"
    assert last.to_state == "received"


def test_ambiguity_goes_to_pending_manual_list(service, tmp_path):
    """歧义进待人工处理清单，带候选住院号与来源文件路径。"""
    pack_a = write_case_pack(tmp_path / "pack_a")
    pack_b = write_case_pack(tmp_path / "pack_b", discharge="2026-03-09 16:40")

    with pytest.raises(EntityAmbiguityError):
        service.bind([candidate_from_pack(pack_a), candidate_from_pack(pack_b)])

    pending = service.pending_list()
    assert len(pending) == 1
    entry = pending[0]
    assert entry["kind"] == AmbiguityKind.DUPLICATE_INPATIENT_NO.value
    assert entry["error_code"] == "E1301"
    assert entry["candidate_inpatient_nos"] == [INPATIENT_NO]
    assert set(entry["source_paths"]) == {str(pack_a), str(pack_b)}
    assert entry["status"] == "pending"
    assert entry["created_at"]

    # 人工处理完一条：清单可标记已处理
    assert service.store.resolve_pending(entry["id"]) is True
    assert service.pending_list() == []
    assert len(service.store.list_pending(status="resolved")) == 1


# —— ⑥ 住院号缺失 → 显式报错 ——


def test_missing_inpatient_no_is_explicit_error(service):
    """没有住院号就没有主键：显式报错，不猜。"""
    with pytest.raises(EntityIdentityMissingError) as excinfo:
        service.bind([])

    assert excinfo.value.code is ErrorCode.ENTITY_IDENTITY_MISSING
    assert excinfo.value.code.value == "E1304"


def test_package_without_registration_yields_no_candidate(service, tmp_path):
    """包里没有住院登记信息：取不到候选，交由上层按身份缺失处理。"""
    empty = tmp_path / "empty_pack"
    empty.mkdir()
    (empty / "出院记录.txt").write_text("出院记录\n患者一般情况良好。\n", encoding="utf-8")

    package = load_case_pack(empty)
    assert candidates_from_package(package, source_path=str(empty)) == []

    with pytest.raises(EntityIdentityMissingError):
        service.bind(candidates_from_package(package, source_path=str(empty)))
