import asyncio
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import deepseek
import kb
import main
import prompt
import session


def model_reply(text):
    def run(*args, **kwargs):
        for i in range(0, len(text), 4):
            yield 'delta', text[i:i + 4]
        return text, []
    return run


class AnswerGroundingTests(unittest.TestCase):
    def setUp(self):
        sessions = patch.object(session, '_SESSIONS', {})
        sessions.start()
        self.addCleanup(sessions.stop)

    def ask(self, user, driver, sid='test'):
        async def collect():
            response = main.chat(main.ChatRequest(session_id=sid, message=user))
            return [frame async for frame in response.body_iterator]

        with patch.object(deepseek, 'run_turn', side_effect=driver), patch.object(session, 'persist_all'):
            frames = asyncio.run(collect())
        events = []
        for frame in frames:
            if frame.startswith('event: '):
                kind, data = frame.strip().split('\n', 1)
                events.append((kind[7:], json.loads(data[6:])))
        self.assertEqual(events[-1][0], 'done', events)
        return ''.join(data['text'] for kind, data in events if kind == 'delta'), events[-1][1]

    def test_clear_retains_unmentioned_and_survives_reload_then_rewind(self):
        self.ask('我读软件工程，喜欢整理数据。', model_reply(
            '收到。\n【已纳入】专业=软件工程；兴趣=正向:喜欢整理数据/负向:不喜欢直播'))
        reply, done = self.ask('别再参考我喜欢整理数据，想做剪辑实习。', model_reply(
            '接下来按剪辑实习来聊。\n【已纳入】专业=null；兴趣=正向:clear/负向:null；目标=剪辑实习'))
        self.assertNotIn('clear', reply)
        self.assertIn('本次已停止纳入：正向兴趣。', reply)
        self.assertEqual(done['state']['major'], '软件工程')
        self.assertEqual(done['state']['interest'], {'positive': None, 'negative': '不喜欢直播'})
        self.assertEqual(done['state']['target'], '剪辑实习')
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as directory:
            with patch.object(session, '_DATA_DIR', directory), patch.object(
                    session, '_PERSIST_PATH', str(Path(directory) / 'sessions.json')):
                session.persist_all()
                session._SESSIONS.clear()
                self.assertEqual(session.load_all(), 1)
        saved = session.get('test')
        self.assertIsNone(saved['state']['interest']['positive'])
        self.assertNotIn('兴趣正向：喜欢整理数据', prompt.build_system(saved))
        self.assertIn('不得从历史重新纳入已撤回的信息', prompt.build_system(saved))
        self.assertEqual(session.rewind(saved, 1), '别再参考我喜欢整理数据，想做剪辑实习。')
        self.assertEqual(saved['state']['interest']['positive'], '喜欢整理数据')
        self.assertIsNone(saved['state']['target'])

    def test_raw_claims_never_reach_delta_or_history(self):
        text, done = self.ask('剪辑实习要练什么？', model_reply(
            '我去查了岗位原文。\n剪辑出现率 56%。\n先剪一段 30 秒的视频。\n'
            '【已纳入】目标=剪辑实习'))
        self.assertEqual(done['tools_used'], [])
        self.assertNotIn('56%', text)
        self.assertNotIn('查了岗位', text)
        self.assertIn('30 秒', text)
        self.assertNotIn('56%', session.get('test')['history'][-1]['content'])

    def test_normal_advice_still_streams(self):
        text, _ = self.ask('给两条建议。', model_reply(
            '给你 2 条建议：\n先剪 30 秒，再写 3 条复盘。\n【已纳入】目标=null'))
        self.assertIn('给你 2 条建议：', text)
        self.assertIn('再写 3 条复盘。', text)

    def test_withdrawn_fact_cannot_return_from_stale_model_output(self):
        self.ask('我喜欢整理数据，不喜欢直播。', model_reply(
            '收到。\n【已纳入】兴趣=正向:整理数据/负向:直播'))
        stale = model_reply('因为你喜欢整理数据，推荐数据分析。\n【已纳入】兴趣=正向:整理数据')
        text, done = self.ask('不要再参考整理数据，保留不喜欢直播。', stale)
        self.assertNotIn('推荐数据分析', text)
        self.assertEqual(done['state']['interest'], {'positive': None, 'negative': '直播'})
        history = session.model_history(session.get('test'))
        self.assertTrue(history)
        rendered_history = '\n'.join(item['content'] for item in history)
        self.assertNotIn('整理数据', rendered_history)
        self.assertIn('【已撤回信息】', rendered_history)
        text, done = self.ask('现在推荐一个方向。', stale)
        self.assertNotIn('整理数据', text)
        self.assertIsNone(done['state']['interest']['positive'])
        text, done = self.ask('请重新纳入整理数据。', stale)
        self.assertEqual(done['state']['interest']['positive'], '整理数据')
        self.assertIn('整理数据', text)
        session.rewind(session.get('test'), 3)
        self.assertTrue(session.mentions_withdrawn(session.get('test'), '整理数据'))

    def test_scoped_missing_stat_does_not_fall_back_to_parent(self):
        def driver(*args, evidence, **kwargs):
            evidence.update(kb.direction_evidence(kb.read_direction('运营/内容')))
            return (yield from model_reply('【招聘统计:运营/内容|技能:视频剪辑】\n'
                                           '剪映是标配。\n【已纳入】目标=剪辑实习')())
        text, _ = self.ask('剪辑实习里多少岗位要求剪映？', driver)
        self.assertIn('没有剪辑实习岗位子集', text)
        self.assertNotIn('112/1211', text)
        self.assertNotIn('标配', text)

    def test_short_modes_and_non_market_percent(self):
        text, _ = self.ask('没做过 PRD，只给一个练习。', model_reply(
            '你没做过任何项目。\n还要做另一个任务。\n【已纳入】目标=产品经理'))
        self.assertEqual([line.split('：')[0] for line in text.strip().splitlines()], ['任务', '产出', '验收'])
        self.assertNotIn('没做过任何项目', text)
        text, _ = self.ask('只问一个有区分度的问题。', model_reply(
            '你愿意写脚本吗？\n你愿意做投流吗？\n【已纳入】目标=null'))
        self.assertEqual(text.strip(), '你愿意写脚本吗？')
        text, _ = self.ask('目标改为剪辑实习，只确认。', model_reply(
            '下面给你一个计划。\n【已纳入】目标=剪辑实习'))
        self.assertEqual(text.strip(), '已更新本次参考信息。')
        self.assertIn('80%', main._render_answer_line('写一份 PRD，覆盖 80% 的核心场景。', {}))

    def test_single_exercise_has_deterministic_fallback_with_constraints(self):
        text, _ = self.ask('我想做数据分析，只有两小时、零预算，只给一个练习。',
                           model_reply('我建议先了解 SQL 和 Excel，再做一个项目。\n【已纳入】目标=数据分析'))
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith('任务：'))
        self.assertIn('120 分钟内', lines[0])
        self.assertTrue(lines[1].startswith('产出：'))
        self.assertTrue(lines[2].startswith('验收：'))
        self.assertNotIn('请重试', text)

    def test_only_successful_current_tool_can_supply_canonical_stats(self):
        def fake_call(messages, tools=None):
            if messages[-1]['role'] != 'tool':
                return '', [{'id': 'tool-1', 'type': 'function', 'function': {
                    'name': 'read_direction', 'arguments': '{"direction_key":"运营/内容"}'}}]
            self.assertIn('【招聘统计:运营/内容|技能:视频剪辑】', messages[-1]['content'])
            text = ('剪辑实习的出现率是 56%。\n【招聘统计:运营/内容|技能:视频剪辑】\n'
                    '【招聘统计:技术/算法|技能:视频剪辑】\n【已纳入】目标=剪辑实习')
            yield 'delta', text
            return text, []

        with patch.object(deepseek, '_sse_stream_call', side_effect=fake_call):
            text, done = self.ask('查内容方向', deepseek.run_turn)
        self.assertEqual(done['tools_used'], ['read_direction'])
        self.assertIn('112/1211 条（9%）', text)
        self.assertIn('不是某个细分岗位的比例', text)
        self.assertIn('库2_26_运营-内容.md', text)
        self.assertNotIn('56%', text)
        self.assertNotIn('技术/算法', text)
        text, _ = self.ask('继续', model_reply('【招聘统计:运营/内容|技能:视频剪辑】\n【已纳入】目标=null'))
        self.assertNotIn('112/1211', text)

    def test_miss_or_uncategorized_provides_no_evidence(self):
        for query in ('剪辑实习', '样例不存在方向', '其他/未分类'):
            self.assertEqual(kb.direction_evidence(kb.read_direction(query)), {})

    def test_direction_evidence_uses_current_kb_snapshot_date(self):
        usage = Path(os.environ['COMPASS_ROOT'], 'kb_upload/kb2_岗位需求库/00_使用说明.md').read_text(
            encoding='utf-8')
        snapshot_date = re.search(r'截至\s+(\d{4}-\d{2}-\d{2})\s+的[^\n]*?招聘快照', usage).group(1)
        evidence = kb.direction_evidence(kb.read_direction('运营/内容'))['运营/内容|总量']
        self.assertIn(f'招聘快照 {snapshot_date}', evidence)
        self.assertNotIn('招聘快照 2026-11', evidence)
    def test_ability_prompt_distinguishes_sources(self):
        rules = prompt.build_system(session._new_session())
        for text in ('课程涉及，个人掌握程度未知', '用户自述', '项目、作品或实习', '不写「缺失」'):
            self.assertIn(text, rules)

    def test_prompt_carries_current_market_boundaries(self):
        root = Path(os.environ['COMPASS_ROOT'])
        rules = prompt.build_system(session._new_session())
        for text in (
                '技能“提及率”只是词表命中正文的比例',
                '不是必备率、硬性要求率或实际需求率',
                '熟练掌握”和“了解/优先”都会计为提及',
                '物业管理不进入推荐池',
                '266 条原始 JD 中 240 条',
                '必须先调用 read_direction',
                '未读分片时只能给明确标注为探索性建议的通用练习'):
            self.assertIn(text, rules)
        self.assertIn('121,898', rules)
        self.assertIn('117,557', rules)
        self.assertNotIn('约 7.6% 是 AI 产品岗', rules)
        self.assertNotIn('物业管理 90.5%', rules)
        preview = (root / '职途罗盘/frontend/preview.html').read_text(encoding='utf-8')
        self.assertIn('数据快照：<b>2026-12-19</b>', preview)
        self.assertNotIn('数据快照：<b>2026-11</b>', preview)
    def test_prompt_source_docs_reject_stale_market_language(self):
        root = Path(os.environ['COMPASS_ROOT'])
        paths = (
            root / 'web_agent_upload/角色设定_职途罗盘.md',
            root / 'web_agent_upload/上传清单与资料说明.md',
            root / 'kb_upload/00_使用说明.md',
            root / 'kb_upload/kb2_岗位需求库/00_使用说明.md',
        )
        combined = '\n'.join(path.read_text(encoding='utf-8') for path in paths)
        for stale in ('技能出现率', '出现率越高', '出现率是保守估计', '约 7.6% 是 AI 产品岗', '物业管理 90.5%'):
            self.assertNotIn(stale, combined)
        for current in ('117,557', '116,694', '技能提及率', '不是必备率', '不等于可推荐'):
            self.assertIn(current, combined)


if __name__ == '__main__':
    unittest.main()
