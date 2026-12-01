"""Synthetic contracts without copied game addresses or tokens."""
from types import SimpleNamespace
import struct
import unittest
from unittest.mock import Mock

from deskrawl_assistant.profile_fields import field_offset
from deskrawl_assistant.native_memory import MemoryReadError
from deskrawl_assistant.native_dispatcher import NativeActionError
from deskrawl_assistant.game_actions import _chest_arguments
from deskrawl_assistant.world_boss import PUMPKIN, LEVIATHAN, pumpkin_option, pumpkin_status
from deskrawl_assistant.managed_mode import ManagedMode
from deskrawl_assistant.synthesis_runtime import SynthesisRuntime
from tests.test_managed_mode import settings, after_rewards, verified
from tests.test_farming_cycles import scene
from tools.equipment_effect_text import render_equipment_effect


def boss_rows(remaining=2):
    return {'Normal': [
        {'map_id': PUMPKIN, 'can_enter': False, 'world_boss': {'available': True, 'open': False, 'remaining': 100}},
        {'map_id': LEVIATHAN, 'can_enter': remaining > 0,
         'world_boss': {'available': True, 'open': True, 'remaining': remaining}}]}


class FieldMappingTests(unittest.TestCase):
    def context(self, fields):
        return SimpleNamespace(types={'Example': {'fields': fields}})

    def test_shifted_fields_resolve_by_stable_key_not_current_name(self):
        source = self.context([{'name': 'reused', 'legacyOffset': 32, 'rawRegistrationOffset': 64},
                               {'name': 'old_name', 'rawRegistrationOffset': 32}])
        self.assertEqual(field_offset(source, 'Example', 32), 64)
        with self.assertRaises(MemoryReadError): field_offset(source, 'Example', 48)

    def test_ambiguous_static_or_invalid_mapping_fails_closed(self):
        for rows in ([{'legacyOffset': 1, 'rawRegistrationOffset': 32}]*2,
                     [{'legacyOffset': 1, 'rawRegistrationOffset': 32, 'isStatic': True}],
                     [{'legacyOffset': 1, 'rawRegistrationOffset': True}],
                     [{'legacyOffset': 1, 'rawRegistrationOffset': -1}]):
            with self.subTest(rows=rows), self.assertRaises(MemoryReadError):
                field_offset(self.context(rows), 'Example', 1)

    def test_original_profiles_and_minimal_copied_readers_keep_original_layout(self):
        for source in (self.context([{'rawRegistrationOffset': 32}]), SimpleNamespace(), Mock()):
            self.assertEqual(field_offset(source, 'Example', 32), 32)


class ChestArgumentsTests(unittest.TestCase):
    def method(self, count, authorized=False):
        types = ['System.Int32', 'System.Boolean', 'SyntheticContext', 'Other'][:count]
        return {'parameters': [{'resolvedType': t} for t in types],
                **({'optional_null_parameters': [2]} if authorized else {})}

    def test_original_and_explicitly_verified_optional_context(self):
        self.assertEqual(len(_chest_arguments(self.method(2), 3)), 2)
        args = _chest_arguments(self.method(3, True), 3)
        self.assertEqual(len(args), 3); self.assertEqual(args[-1].value, 0)

    def test_unverified_abi_never_builds_an_invocation(self):
        for method in (self.method(1), self.method(3), self.method(4), {'parameters': []}):
            with self.assertRaises(NativeActionError): _chest_arguments(method, 3)


class ActiveWorldBossTests(unittest.TestCase):
    def test_open_boss_selected_even_after_its_daily_quota_is_spent(self):
        for remaining in (2, 0):
            state = {'maps_by_difficulty': boss_rows(remaining)}
            self.assertEqual(pumpkin_option(state, 'Normal')['map_id'], LEVIATHAN)
            self.assertEqual(pumpkin_status(state, 'Normal')[0], 'ready' if remaining else 'unavailable')

    def test_priority_replay_follow_selected_boss_preserving_repeat_quota(self):
        cfg = settings(); cfg['pumpkin'] = {'enabled': True, 'difficulty': 'Normal'}
        cfg['farming'].update(enabled=True, dungeon_id='a', difficulty='Normal')
        town = scene(None, town=True); town['scene']['maps_by_difficulty'] = boss_rows()
        engine = ManagedMode(cfg); engine.start(town)
        action = engine.next_action(town)
        self.assertEqual(action['dungeon_id'], LEVIATHAN); verified(engine, action)
        world = scene(LEVIATHAN, status='success', run_id='synthetic-finished')
        world['scene']['maps_by_difficulty'] = boss_rows()
        world['scene']['completion_visible'] = {'CombatMapCompletionUI': True}
        action = after_rewards(engine, world)
        self.assertEqual((action['kind'], action['dungeon_id']), ('enter_dungeon', LEVIATHAN))
        self.assertEqual(engine.repeat_completed, 0)


class MixedCubeRecipeTests(unittest.TestCase):
    def test_non_rune_recipes_and_six_item_reroll_do_not_block_upgrades(self):
        for online in (False, True):
            with self.subTest(online=online):
                reader = Mock(); reader.module = {'base': 0}
                actions = SimpleNamespace(reader=reader, profile={'statics': {'ey': 8000}})
                runtime = SynthesisRuntime(actions); runtime._gold = Mock(return_value=900000)
                runtime._singleton = Mock(side_effect=lambda c,n: {'CloudClient': 2000, 'RuneManager': 7000}[n])
                c = Mock(); c.verify.side_effect = lambda o,n: o; c.klass.side_effect = lambda o,n: o
                pointers = {132:1000, 1080:6000, 2448:3000, 3016:12000, 3032:13000, 1040:13000,
                            7056:14000, 8000:8000, 8184:9000}
                integers = {232:int(online), 3024:5, 9004:2, 6160:2}
                strings = {12000:'synthetic-rules'}
                for obj,source,target,amount,cost in ((4000,0,1,9,80000),(5000,3,3,6,100),(6000,5,8,1,1)):
                    integers.update({obj+16:source, obj+20:amount, obj+24:target, obj+32:cost, obj+36:amount, obj+40:cost})
                    pointers[obj+16] = obj+10000; pointers[obj+24] = obj+20000
                    names = {0:'Uncommon', 1:'Rare', 3:'RuneSet', 5:'Divine', 8:'CombatEnchantment'}
                    strings[obj+10000] = names[source]; strings[obj+20000] = names[target]
                c.ptr.side_effect = pointers.__getitem__; c.integer.side_effect = integers.__getitem__
                c.number.return_value = 1.; reader.string.side_effect = strings.__getitem__
                c.array.side_effect = lambda o,*a,**k: [struct.pack('<Q', p) for p in (4000,5000,6000)] if o==13000 else []
                result = runtime._runes(c, 100, 200)
                self.assertEqual(len(result['recipes']), 1)
                self.assertEqual(result['recipes'][0]['gold_cost'], 80000)
                reader.memory.write.assert_not_called()


class CenterAxisDescriptionTests(unittest.TestCase):
    def test_link_and_finite_parameters_required(self):
        text = lambda key: '中心伤害提高{damage}'
        resolver = lambda file,path: ('AbilityData', 'SyntheticAbility', b'')
        raw = struct.pack('<iqff', 0, 123, 10, .6)
        self.assertEqual(render_equipment_effect('EquipmentEffect_AbilityCenterDamage', raw, text,
                         effect_key='Synthetic', resolve=resolver), '中心伤害提高60%')
        for data in (raw[:16], struct.pack('<iqff', 0, 123, 10, float('nan'))):
            with self.assertRaises(ValueError):
                render_equipment_effect('EquipmentEffect_AbilityCenterDamage', data, text, resolve=resolver)
