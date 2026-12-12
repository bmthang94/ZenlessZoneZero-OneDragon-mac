from zzz_od.auto_battle.atomic_op.btn_common import AtomicSplitAttack
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum


class AtomicBtnNormalAttack(AtomicSplitAttack):
    attack = BattleStateEnum.BTN_SWITCH_NORMAL_ATTACK
