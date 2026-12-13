# -*- coding: utf-8 -*-
"""LiveCaption 5.1 纯函数单元测试（2026-12-10 加入）。

只测不碰硬件/网络/界面的纯逻辑：断句、译文拼接、术语替换、拼 prompt、
导出格式等。改版前跑一遍，红了说明行为变了——先想清楚是不是故意的。

运行（在本目录下）：
    py -m unittest test_5_1_pure -v

注意：导入主程序模块会执行它顶层的代理环境设置（NO_PROXY 等），
只影响本测试进程，不影响正在运行的 LiveCaption。
"""
import importlib.util
import os
import queue
import struct
import sys
import tempfile
import types
import unittest
from pathlib import Path


def _load_app():
    here = Path(__file__).resolve().parent
    candidates = []
    env = os.environ.get('LIVECAPTION_SRC')
    if env:
        candidates.append(Path(env))
    candidates += [here / name for name in
                   ('LiveCaption.py',)]
    for path in candidates:
        if path.exists():
            break
    else:
        raise RuntimeError('找不到 LiveCaption 源码（LiveCaption.py）')
    # 无图形环境时给 tkinter 打桩，保证纯函数测试在任何机器上能跑
    try:
        import tkinter  # noqa: F401
    except Exception:
        stub = types.ModuleType('tkinter')
        for name in ('filedialog', 'messagebox', 'ttk'):
            sub = types.ModuleType(f'tkinter.{name}')
            setattr(stub, name, sub)
            sys.modules[f'tkinter.{name}'] = sub
        sys.modules['tkinter'] = stub
    spec = importlib.util.spec_from_file_location('livecaption_app', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lc = _load_app()


class TextHelpersTest(unittest.TestCase):
    def test_norm_src_ignores_case_and_punctuation(self):
        self.assertEqual(lc._norm_src("Hello, World! It's me."), 'hello world it s me')
        self.assertEqual(lc._norm_src(''), '')
        self.assertEqual(lc._norm_src(None), '')

    def test_clean_text_collapses_whitespace(self):
        self.assertEqual(lc.clean_text('  a   b\n c '), 'a b c')
        self.assertEqual(lc.clean_text(None), '')

    def test_is_placeholder_zh(self):
        self.assertTrue(lc.is_placeholder_zh(''))
        self.assertTrue(lc.is_placeholder_zh('翻译中…'))
        self.assertTrue(lc.is_placeholder_zh('（翻译失败：超时）'))
        self.assertFalse(lc.is_placeholder_zh('你好。'))

    def test_elapsed_at_continuous_timeline(self):
        self.assertEqual(lc.elapsed_at(10.0, None, 99.0), 10.0)
        self.assertEqual(lc.elapsed_at(10.0, 100.0, 112.5), 22.5)

    def test_join_zh(self):
        self.assertEqual(lc._join_zh('你好', '世界'), '你好世界')
        self.assertEqual(lc._join_zh('hello', 'world'), 'hello world')
        self.assertEqual(lc._join_zh('你好', '。'), '你好。')
        self.assertEqual(lc._join_zh('', 'x'), 'x')
        self.assertEqual(lc._join_zh('x', ''), 'x')

    def test_cjk_chars_and_overlap(self):
        self.assertEqual(lc.cjk_chars('hello世界a'), 2)
        self.assertAlmostEqual(
            lc.text_overlap('the quick brown fox', 'the quick red fox'), 0.75)
        self.assertAlmostEqual(lc.text_overlap('你好世界', '你好朋友'), 0.5)
        self.assertEqual(lc.text_overlap('', 'x'), 0.0)

    def test_local_mode_round_trip(self):
        self.assertEqual(lc._local_mode_value(lc._local_mode_label('final')), 'final')
        self.assertEqual(lc._local_mode_value(lc._local_mode_label('preview')), 'preview')
        self.assertEqual(lc._local_mode_label('anything-else'), lc.LOCAL_MODE_PREVIEW_LABEL)


class BoundedQueueTest(unittest.TestCase):
    def test_push_job_drops_oldest_when_full(self):
        jobs = queue.Queue(maxsize=2)
        skipped = []
        lc.push_job(jobs, (1, 'a'), skipped.append)
        lc.push_job(jobs, (2, 'b'), skipped.append)
        lc.push_job(jobs, (3, 'c'), skipped.append)
        self.assertEqual(skipped, [1])
        self.assertEqual([jobs.get_nowait()[0], jobs.get_nowait()[0]], [2, 3])


class AudioHelpersTest(unittest.TestCase):
    def test_pcm_peak(self):
        raw = struct.pack('<4h', 0, 16384, -16384, 100)
        self.assertAlmostEqual(lc.pcm_peak(raw), 0.5)
        self.assertEqual(lc.pcm_peak(b''), 0.0)

    def test_to_pcm16_mono_passthrough_and_downmix(self):
        raw = struct.pack('<4h', 1, 2, 3, 4)
        self.assertEqual(lc.to_pcm16_mono(raw, 16000, 1), raw)
        stereo = struct.pack('<8h', *range(8))
        self.assertEqual(len(lc.to_pcm16_mono(stereo, 16000, 2)), 8)
        self.assertEqual(lc.to_pcm16_mono(b'', 8000, 1), b'')


class DirectionAndPromptTest(unittest.TestCase):
    def test_detect_direction(self):
        self.assertEqual(lc.detect_direction('hello world'), 'en2zh')
        self.assertEqual(lc.detect_direction('你好世界这是一个测试'), 'zh2en')
        self.assertEqual(lc.detect_direction(''), 'en2zh')
        self.assertEqual(lc.detect_direction('你好', '英文 → 中文'), 'en2zh')
        self.assertEqual(lc.detect_direction('hello', '中文 → 英文'), 'zh2en')

    def test_is_mt_model(self):
        self.assertTrue(lc.is_mt_model('hy-mt3:1.8b'))
        self.assertTrue(lc.is_mt_model('hunyuan-mt-7b'))
        self.assertFalse(lc.is_mt_model('qwen3.5:2b'))
        self.assertFalse(lc.is_mt_model(None))

    def test_flat_prompt_is_instruction_plus_text_only(self):
        # 红线：混元裸模板会把上下文/术语当待译文本复述（实测事故），
        # 所以扁平 prompt 永远只能是「一句指令 + 正文」，一条 user 消息。
        msgs = lc.build_flat_prompt(
            'Hello there.', [('old en', '旧译文')], [('deadline', '截止时间')])
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]['role'], 'user')
        self.assertEqual(
            msgs[0]['content'],
            '把下面这段英文翻译成中文，只输出译文，不要解释。\n\nHello there.')
        self.assertNotIn('旧译文', msgs[0]['content'])
        self.assertNotIn('截止时间', msgs[0]['content'])

    def test_flat_prompt_zh2en(self):
        msgs = lc.build_flat_prompt('你好。', [], [])
        self.assertTrue(msgs[0]['content'].startswith('Translate the following Chinese'))
        self.assertTrue(msgs[0]['content'].endswith('你好。'))

    def test_build_messages_en2zh(self):
        msgs = lc.build_messages(
            'The deadline is ready.',
            [('Previous line.', '上一句。')],
            [('deadline', '截止时间')])
        self.assertEqual([m['role'] for m in msgs], ['system', 'user'])
        body = msgs[1]['content']
        self.assertIn('deadline → 截止时间', body)
        self.assertIn('- Previous line. / 上一句。', body)
        self.assertTrue(body.endswith('The deadline is ready.'))

    def test_strip_mt_echo(self):
        self.assertEqual(
            lc.strip_mt_echo('把下面这段英文翻译成中文，只输出译文，不要解释。\n你好，世界。'),
            '你好，世界。')
        self.assertEqual(
            lc.strip_mt_echo('术语（必须采用）：deadline → 截止时间 你好。'), '你好。')
        self.assertEqual(lc.strip_mt_echo('你好。'), '你好。')

    def test_strip_mt_echo_streaming_holds_partial_prefix(self):
        self.assertEqual(lc.strip_mt_echo('术语（必', streaming=True), '')
        self.assertEqual(lc.strip_mt_echo('你好。', streaming=True), '你好。')

    def test_clean_translation(self):
        self.assertEqual(lc.clean_translation('```\n译文：你好。\n```'), '你好。')
        self.assertEqual(lc.clean_translation('“你好。”'), '你好。')
        self.assertEqual(lc.clean_translation(''), '')
        self.assertEqual(lc.clean_translation(None), '')


class AsrPostprocessTest(unittest.TestCase):
    def test_number_parsing(self):
        self.assertEqual(lc._pp_cn2int('十五'), 15)
        self.assertEqual(lc._pp_cn2int('二十三'), 23)
        self.assertEqual(lc._pp_cn2int('一百'), 100)
        self.assertIsNone(lc._pp_cn2int('abc'))
        self.assertEqual(lc._pp_en2int('fifteen'), 15)
        self.assertEqual(lc._pp_en2int('twenty-three'), 23)
        self.assertEqual(lc._pp_num_value('42'), 42)

    def test_join_model_numbers(self):
        self.assertEqual(
            lc._pp_join_model_numbers('the A B 十五 C unit'), 'the AB15C unit')
        self.assertEqual(lc._pp_join_model_numbers('E Plus 二 unit'), 'Eplus 2 unit')
        self.assertEqual(lc._pp_join_model_numbers('三 X L'), '3XL')

    def test_plain_replacement_preserves_initial_case(self):
        pp = lc.AsrPostprocessor([{'wrong': 'slippin jimmy', 'right': "Slippin' Jimmy"}])
        self.assertEqual(pp.process('call slippin jimmy now'), "call Slippin' Jimmy now")
        self.assertEqual(pp.process(''), '')

    def test_near_any_context_gate(self):
        pp = lc.AsrPostprocessor([{
            'wrong': 'jimmy', 'right': 'Jimmy',
            'context': {'type': 'near_any', 'words': ['call'], 'window': 10}}])
        self.assertEqual(pp.process('call jimmy'), 'call Jimmy')
        self.assertEqual(pp.process('jimmy went home alone today'),
                         'jimmy went home alone today')

    def test_preceded_by_context_gate(self):
        pp = lc.AsrPostprocessor([{
            'wrong': 'max', 'right': 'Max',
            'context': {'type': 'preceded_by', 'text': 'E '}}])
        self.assertEqual(pp.process('the E max unit'), 'the E Max unit')
        self.assertEqual(pp.process('maximum value'), 'maximum value')


class GlossaryTest(unittest.TestCase):
    def test_parse_and_hits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'glossary.txt'
            path.write_text(
                '# 注释行\ndeadline = 截止时间\nsoftware update\t软件更新\n坏行没有分隔符\n',
                'utf-8')
            glossary = lc.Glossary(path)
            self.assertEqual(glossary.items,
                             [('deadline', '截止时间'), ('software update', '软件更新')])
            self.assertEqual(glossary.hits_text('The deadline is ready.'),
                             [('deadline', '截止时间')])
            # 词边界：deadlines 不应命中 deadline
            self.assertEqual(glossary.hits_text('Many deadlines here.'), [])
            self.assertEqual(glossary.hits_text('请确认截止时间。'),
                             [('deadline', '截止时间')])


class ChunkerTest(unittest.TestCase):
    def test_final_emits_segment(self):
        chunker = lc.Chunker()
        out = chunker.feed('The deadline is ready for review.', '', 10.0, final=True)
        self.assertEqual([s.text for s in out],
                         ['The deadline is ready for review.'])

    def test_observe_then_identical_final_does_not_double_emit(self):
        # partial 阶段已提交的整句，final 再来一遍相同文本不能重复上屏
        chunker = lc.Chunker()
        out = chunker.observe('The deadline is ready for review.', '', 20.0)
        self.assertEqual([s.text for s in out],
                         ['The deadline is ready for review.'])
        again = chunker.feed('The deadline is ready for review.', '', 21.0, final=True)
        self.assertEqual(again, [])

    def test_partial_does_not_emit_until_final(self):
        chunker = lc.Chunker()
        self.assertEqual(
            chunker.feed('partial words coming in', '', 40.0, final=False), [])
        out = chunker.feed('partial words coming in now.', '', 41.0, final=True)
        self.assertEqual([s.text for s in out], ['partial words coming in now.'])

    def test_observe_complete_sentence_emits(self):
        chunker = lc.Chunker(hold_seconds=3.0)
        out = chunker.observe('We need to check the delivery schedule today.', '', 20.0)
        self.assertEqual([s.text for s in out],
                         ['We need to check the delivery schedule today.'])
        self.assertEqual(chunker.tick(24.5), [])

    def test_pause_seconds_by_mode(self):
        self.assertEqual(lc.Chunker(hold_seconds=3.0).pause_seconds, 3.0)
        self.assertEqual(
            lc.Chunker(mode='快速出字', hold_seconds=3.0).pause_seconds, 1.5)


class ExportTest(unittest.TestCase):
    def test_srt_time(self):
        self.assertEqual(lc.srt_time(0), '00:00:00,000')
        self.assertEqual(lc.srt_time(61.5), '00:01:01,500')
        self.assertEqual(lc.srt_time(3661.25), '01:01:01,250')
        self.assertEqual(lc.srt_time(1.9996), '00:00:02,000')
        self.assertEqual(lc.srt_time(-5), '00:00:00,000')

    def test_build_srt_excludes_placeholder_zh(self):
        srt = lc.build_srt([
            {'t0': 0.0, 'en': 'Hello world.', 'zh': '你好，世界。'},
            {'t0': 3.0, 'en': 'Next line here.', 'zh': '翻译中…'},
        ])
        self.assertIn('1\n00:00:00,000 --> 00:00:01,200\n你好，世界。\nHello world.', srt)
        self.assertIn('2\n00:00:03,000 --> 00:00:04,200\nNext line here.', srt)
        self.assertNotIn('翻译中', srt)

    def test_build_txt_speaker_prefix(self):
        txt = lc.build_txt([{'en': 'Hello.', 'zh': '你好。', 'speaker': '1'}])
        self.assertEqual(txt, '[1] Hello.\n你好。\n')

    def test_build_markdown(self):
        md = lc.build_markdown(
            [{'en': 'Hello.', 'zh': '你好。', 'speaker': '2', 'wall': 0}],
            '测试记录')
        self.assertTrue(md.startswith('# 测试记录'))
        self.assertIn('> Hello.', md)
        self.assertIn('你好。', md)
        self.assertIn('Speaker 2', md)

    def test_lighten_color(self):
        self.assertEqual(lc.lighten_color('#000000'), '#1e1e1e')
        self.assertEqual(lc.lighten_color('#ffffff'), '#ffffff')
        self.assertEqual(lc.lighten_color('red'), 'red')


class StartupLogTest(unittest.TestCase):
    def test_missing_briefly_is_str_without_stale_filename(self):
        brief = lc.missing_briefly()
        self.assertIsInstance(brief, str)
        self.assertNotIn('LiveCaption_3_1', brief)

    @unittest.skipUnless(hasattr(lc, 'log_optional_deps'),
                         '旧版源码没有 log_optional_deps')
    def test_log_optional_deps_logs_exactly_one_line(self):
        calls = []

        class FakeLogger:
            def info(self, *args):
                calls.append(('info', args))

            def warning(self, *args):
                calls.append(('warning', args))

        lc.log_optional_deps(FakeLogger())
        self.assertEqual(len(calls), 1)
        level, args = calls[0]
        self.assertIn(level, ('info', 'warning'))
        self.assertTrue(
            args[0].startswith('可选依赖齐全') or args[0].startswith('缺少可选依赖'))


class SmartTurnPureTest(unittest.TestCase):
    """2026-12-12 语义断句（Smart Turn）纯逻辑：恢复检测、默认开、缺模型降级。"""

    def _tone(self, seconds, amp=0.3, freq=220):
        import numpy as np
        t = np.arange(int(seconds * lc.TARGET_RATE)) / lc.TARGET_RATE
        return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)

    def test_speech_resumed_detects_new_speech(self):
        import numpy as np
        ref = self._tone(2.0)
        tail = np.concatenate([np.zeros(int(0.2 * lc.TARGET_RATE), np.float32),
                               self._tone(0.5)])
        self.assertTrue(lc.LocalAsrSession._speech_resumed(tail, ref))

    def test_speech_resumed_silence_is_false(self):
        import numpy as np
        ref = self._tone(2.0)
        tail = np.zeros(int(0.6 * lc.TARGET_RATE), np.float32)
        self.assertFalse(lc.LocalAsrSession._speech_resumed(tail, ref))

    def test_speech_resumed_short_tail_is_false(self):
        import numpy as np
        ref = self._tone(2.0)
        tail = self._tone(0.1)
        self.assertFalse(lc.LocalAsrSession._speech_resumed(tail, ref))
        self.assertFalse(lc.LocalAsrSession._speech_resumed(None, ref))

    def test_speech_resumed_single_click_is_false(self):
        import numpy as np
        ref = self._tone(2.0)
        tail = np.concatenate([np.zeros(int(0.2 * lc.TARGET_RATE), np.float32),
                               self._tone(0.05),
                               np.zeros(int(0.4 * lc.TARGET_RATE), np.float32)])
        self.assertFalse(lc.LocalAsrSession._speech_resumed(tail, ref))

    def test_tail_silence_after_speech(self):
        import numpy as np
        cur = np.concatenate([self._tone(2.0),
                              np.zeros(int(0.2 * lc.TARGET_RATE), np.float32)])
        self.assertTrue(lc.LocalAsrSession._tail_silence_after_speech(cur))
        self.assertFalse(lc.LocalAsrSession._tail_loud(cur))

    def test_tail_continuous_speech_is_not_silence(self):
        cur = self._tone(2.0)
        self.assertFalse(lc.LocalAsrSession._tail_silence_after_speech(cur))
        self.assertTrue(lc.LocalAsrSession._tail_loud(cur))

    def test_tail_all_silence_is_not_speech_end(self):
        import numpy as np
        cur = np.zeros(int(2.0 * lc.TARGET_RATE), np.float32)
        self.assertFalse(lc.LocalAsrSession._tail_silence_after_speech(cur))
        self.assertFalse(lc.LocalAsrSession._tail_loud(cur))

    def test_config_smart_turn_default_on(self):
        self.assertTrue(lc.Config().smart_turn)

    def test_detector_missing_model_degrades(self):
        calls = []

        class FakeLogger:
            def info(self, *args):
                calls.append(args)

            def warning(self, *args):
                calls.append(args)

        orig = lc._find_model_file
        lc._find_model_file = lambda name: None
        try:
            det = lc.SmartTurnDetector(FakeLogger())
        finally:
            lc._find_model_file = orig
        self.assertFalse(det.available)
        self.assertIsNone(det.probability([0.0] * lc.TARGET_RATE))


if __name__ == '__main__':
    unittest.main()
