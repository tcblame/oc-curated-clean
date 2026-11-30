#!/usr/bin/env python3
"""只读生成逐问题依据候选；不改清单、审核、最终决定、图片或Git。

默认输出同目录的逐问题依据候选.json及逐问题依据核验.json。声明仅在当版完整
实际pass、同对象的组观察与具体challenge check、逐项约束覆盖及现行校验均成立
时进入候选映射。not_present如实表述为当前未见，不冒充原像素已被修复。
这些是待父Agent核对的候选；程序从不apply，也不更改fail或连续通过次数。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import copy
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import re

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[3]
OUT = Path('/mnt/c/Users/15875/.codex/visualizations/2026/11/30/01a22ae8-ca12-7771-949e-750ddb72c01b/74页重审_20261130')
POLICY = 'reader-impact-v1'
NATIVE = {'DS20261126-05-P06', 'DS20261126-08-P02', 'DS20261126-09-P06'}
EXCLUDED = {'DS20261126-02-P03'}
SOFT_FAILS = {'DS20261126-03-P03', 'DS20261126-03-P08', 'DS20261126-05-P02', 'DS20261126-05-P05',
              'DS20261126-06-P01', 'DS20261126-06-P08', 'DS20261126-09-P07', 'DS20261126-10-P02'}
ANCHORS = tuple(sorted(set('''倒计时 有道理 右袖 左袖 袖口 袖扣 扣子 扣眼 针眼 针尖 针线 线圈 线头 白线 白衬衫 白衫 衬衫
剪刀 针线盒 铁盒 奶茶印 三花猫 猫背 红薯 白袜 袜子 短袜 鞋袜 脚踝 后跟 裤腿 创可贴 贴片 雨伞 伞柄 伞把
伞尖 伞面 伞沿 透明伞 书包 背包 包带 包口 侧兜 塑料袋 纸袋 餐盒 圆盒 圆盖 盒盖 盒口 汤碗 碗口 筷子
馄饨 水流 水龙头 酸奶 瓶盖 瓶口 瓶身 汽水 垃圾桶 奶糖 糖纸 糖果 包裹 取件码 淡紫 米白 两支笔 笔尖
借书卡 卡片 折角 书页 书本 书脊 页边 笔记 边注 铅笔 日期戳 黑洞 洗衣机 机门 衣物 洗衣篮 蓝灰篮 奶白篮
橘子 橘袋 果皮 标签 画夹 橡皮 梧桐叶 窗帘 窗户 牛肉干 零食 面袋 面渣 耳机 手机 屏幕 暂停 播放 录音 进度
时间轴 显示屏 计时器 消息 微信 黑板 板擦 粉笔 落款 通知 磁铁 纸片 抹布 水桶 提桶 推车 车轮 前轮 纸箱 台阶 平台 绿棚 雨棚
绑绳 肩膀 手指 手掌 右手 左手 双手 双掌 脚尖 鞋尖 校服 裙子 格裙 校裤 外套 内搭 领结 马尾 星饰 星夹 眼色
气泡 泡尾 尾尖 尾巴 对白 读序 说话人 问答 顺序 灯箱 路灯 绿灯 斑马线 门锁 裁缝铺 门口 桌面 椅子 窗边'''.split()), key=lambda x: (-len(x), x)))
GENERIC = {'人物', '未央', '朋友', '周荞', '张姐', '何姐', '画面', '阅读', '问题', '细节', '通过', '全部', '完整', '一致',
           '可以看到', '实际可见', '清楚可见', '当前画面', '没有发现', '没有问题', '符合要求', '动作成立'}
OBJECT_ALIASES = {
    '气泡与发言': ('气泡', '泡尾', '尾尖', '尾巴', '对白', '问答', '发言', '说话', '提问', '回应'),
    '针': ('针', '针尖', '针眼', '穿针', '缝针', '持针', '稳针', '送针', '补针', '拿针'),
    '缝线': ('白线', '线头', '线圈', '松线', '线尾', '送线', '穿线', '针线'),
    '袖扣': ('袖扣', '扣子', '扣眼', '纽扣'), '白衬衫与布料': ('白衬衫', '白色衬衫', '白衫', '白布', '白衣', '衣料', '布料', '布面', '布背', '袖口', '袖端', '前排扣', '育克'),
    '手部': ('手', '掌', '拇指', '食指', '两指', '托起', '托布', '举布', '举起', '举着', '捏住', '握着', '手持'), '脚与鞋袜': ('脚', '足', '鞋', '袜', '踝', '后跟'),
    '马尾': ('马尾', '高束', '束根', '发尾', '炸发'), '星饰': ('星饰', '星夹', '星形发饰', '黄色发饰', '金星'),
    '主要衣装': ('外套', '校服', '开衫', '上衣', '校裤', '长裤', '格裙', '褶裙', '裙子', '背心', '内搭', '领结', '衣装', '服装', '衣领', '领口', '内领', '领饰', '翻领'),
    '剪刀': ('剪刀', '剪子', '剪尖'), '针线盒': ('针线盒', '铁盒'), '猫': ('三花', '猫'), '红薯': ('红薯', '薯皮'),
    '雨伞': ('雨伞', '伞面', '伞沿', '伞柄', '伞尖', '伞把', '持伞', '撑伞', '收伞', '透明伞'),
    '背包与侧兜': ('书包', '背包', '包带', '侧兜', '包口', '包体', '包型'),
    '餐具': ('碗', '筷', '餐盒', '圆盒', '盒盖', '圆盖', '盒口', '汤', '馄饨'),
    '饮料瓶': ('酸奶', '瓶口', '瓶盖', '瓶身', '汽水', '两瓶'), '糖果与包装': ('奶糖', '糖纸', '裸糖', '糖果', '薄荷糖'),
    '笔': ('两支笔', '签收笔', '笔杆', '圆珠笔', '笔尖'), '书与借书卡': ('书页', '书本', '借书卡', '卡片', '折角', '黑洞', '批注', '边注', '评语', '下划线'),
    '洗衣机': ('洗衣机', '滚筒', '机门', '机顶', '洗程', '洗涤'), '计时显示': ('倒计时', '显示屏', '27分钟', '26:42', '26:18'),
    '洗衣篮': ('洗衣篮', '篮子', '奶白篮', '蓝灰篮', '衣篮'), '橘子': ('橘子', '橘袋', '果皮'),
    '手机与音频设备': ('手机', '屏幕', '耳机', '录音', '播放', '暂停', '音频', 'U盘', 'USB', '波形'),
    '纸与文具': ('标签', '画纸', '橡皮', '画夹', '文件夹', '梧桐叶'), '黑板与通知': ('黑板', '白板', '板面', '通知', '粉笔', '板擦', '落款', '磁铁', '抹布'),
    '车': ('推车', '折叠车', '车轮', '前轮', '车斗', '车把', '横把', '空车', '绑绳'),
    '箱子': ('箱子', '纸箱', '小箱', '中箱', '扁箱', '箱底'), '台阶与落差': ('台阶', '踏面', '阶沿', '高平台', '上平台', '下行', '低巷', '绿棚', '雨棚'),
    '桌椅': ('桌面', '桌边', '桌沿', '椅子', '桌椅', '讲台'), '窗与光照': ('窗户', '窗边', '窗帘', '光照', '阳光', '窗外', '树影'),
}


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def import_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def text(record, keys=('question', 'location', 'observation')):
    return ' '.join(str(record.get(k) or '') for k in keys)


def panels(value):
    value = str(value)
    found = {int(n) for n in re.findall(r'(?:第|格|P|G)\s*([1-4])', value)}
    for name, number in (('第一格', 1), ('第二格', 2), ('第三格', 3), ('第四格', 4), ('首格', 1), ('末格', 4)):
        if name in value:
            found.add(number)
    for listed in re.findall(r'(?:P|G|第|格)\s*([1-4](?:\s*[、,，/+和与及]\s*(?:P|G|第|格)?[1-4])+)', value):
        found.update(int(n) for n in re.findall('[1-4]', listed))
    for a, b in re.findall(r'(?:P|G|第|格)\s*([1-4])\s*[–—至~-]\s*(?:P|G|第|格)?([1-4])', value):
        found.update(range(int(a), int(b) + 1))
    if any(word in value for word in ('全页', '全部四格', '各格', '每格', 'P1–P4')):
        found.update(range(1, 5))
    return found


def overlap(source, actual):
    first, second = panels(source), panels(actual)
    return not first or not second or bool(first & second)


def bound_review(root, record, card, gate, integration):
    """只核文本凭据；不读取session图片输入、原图或任何图像字节。"""
    errors = []
    if not isinstance(record, dict):
        return None, ['report_not_object']
    evidence = record.get('evidence')
    path = (root / str(evidence or '')).resolve()
    if not evidence or not path.is_relative_to(root) or not path.is_file():
        return None, ['immutable_evidence_missing_or_external']
    actual = read(path)
    for key in ('image_id', 'image_version', 'image_sha256', 'context_id', 'outcome', 'reviewed_at'):
        if actual.get(key) != record.get(key):
            errors.append('index_immutable_mismatch:' + key)
    if ((actual.get('image_version'), actual.get('image_sha256')) != (card['version'], card['image_sha256'])
            or actual.get('image_id') != card['image_id']):
        errors.append('not_current_version_and_sha')
    if actual.get('policy_version') != POLICY:
        errors.append('not_reader_impact_policy')
    errors += gate.critical_review_errors(actual) + gate.context_errors(actual, batch_read=True)
    if actual.get('opened_image') is not True or not actual.get('observations') or not gate.review_time(actual.get('reviewed_at')):
        errors.append('actual_full_read_missing')
    trace_path = (root / str(actual.get('context_evidence') or '')).resolve()
    if not trace_path.is_relative_to(root) or not trace_path.is_file():
        errors.append('original_input_receipt_missing')
    else:
        trace = read(trace_path)
        if (trace.get('session_meta', {}).get('id') != actual.get('context_id')
                or trace.get('image_id') != card['image_id']
                or not trace.get('models')
                or any(m != {'model': 'gpt-6-luna', 'effort': 'max'} for m in trace.get('models', []))):
            errors.append('original_single_image_identity_or_model_receipt_mismatch')
        errors += integration.trace_input_errors(root, trace, card)
    return actual, errors


def source_text(issue, group_source, integration):
    return integration.text_of(issue) + ' ' + source_expectation(issue, group_source, integration)


def source_expectation(issue, group_source, integration):
    clean = lambda row: {**row, 'resolved_source_excerpt': row.get('resolved_source_excerpt') or {}}
    return integration.source_expectation(clean(group_source)) or integration.source_expectation(clean(issue))


def coverage_errors(source, old_location, assessment, check, category, *, observation_scope_required=False):
    """比字面anchor更保守：计数、手的数量、具体文字、空间等须有对应观察。"""
    observed = text(assessment, ('location', 'observation')) + ' ' + text(check, ('location', 'observation'))
    errors = []
    if not overlap(old_location, text(assessment, ('location',))) or not overlap(old_location, check.get('location', '')):
        errors.append('source_panel_not_covered')
    if observation_scope_required and not overlap(old_location, assessment.get('observation', '')):
        errors.append('actual_observation_describes_other_panel')
    if not str(assessment.get('observation') or '').strip() or not str(assessment.get('reader_impact') or '').strip():
        errors.append('group_actual_observation_or_impact_missing')
    if re.search(r'双手|两手|双掌|两只手|左右手|一手.{0,8}另一手', source):
        if not re.search(r'双手|两手|双掌|两只手|左右手|一手.{0,16}另.{0,3}手|右手.{0,50}左手|左手.{0,50}右手', observed):
            errors.append('specific_two_hand_constraint_not_observed')
    counts = re.findall(r'(?:唯一|[一二三四五六七八九十两123456789])(?:只|把|支|枚|箱|瓶|级)', source)
    if counts and not any(c in observed for c in counts) and not re.search(r'仅[有剩]|只有|没有.{0,6}(多|额外|第二)|各一|一人一', observed):
        errors.append('specific_count_or_uniqueness_not_observed')
    if re.search(r'接触|触点|托底|稳住|支撑|针眼|扣眼', source) and not re.search(r'接触|托|捏|握|稳|撑|触|穿|夹|捧|针眼|扣眼|针尖', observed):
        errors.append('specific_contact_constraint_not_observed')
    if re.search(r'绿.{0,2}棚|下行|上行|高低|落差|高平台|上平台|低巷', source) and not re.search(r'下行|上行|台阶|高|低|落差|向下|向上', observed):
        errors.append('specific_vertical_relation_not_observed')
    if re.search(r'马尾|束根|炸发|发尾', source) and not re.search(r'马尾|束根|炸发|发尾', observed):
        errors.append('explicit_hair_constraint_not_observed')
    if re.search(r'袜|鞋', source) and category == 'identity_outfit' and not re.search(r'袜|鞋', observed):
        errors.append('visible_footwear_constraint_not_observed')
    if re.search(r'字形|错字|漏句|逐字|原样写|按原文|写[「『“‘]', source) and category == 'exact_text':
        quoted = [s.strip('，。！？：；、,.!? ') for s in re.findall(r'[「『“‘]([^」』”’]+)[」』”’]', source)]
        quoted = [s for s in quoted if len(s) >= 2]
        if quoted and not any(s in observed for s in quoted):
            errors.append('specific_required_text_not_transcribed_in_cited_observation')
    if category == 'balloons_reading' and not re.search(r'气泡|泡尾|尾尖|尾巴|对白|说话|读序|问答|提问|回应|先.{0,8}后', observed):
        errors.append('specific_speech_relation_not_observed')
    if re.search(r'顺序|读序|先.{0,30}(再|后)|最后|高度|高于|递降|第.{0,3}读|从[上左]', source):
        if not re.search(r'先.{0,70}(再|后|接|最后)|上方|下方|较高|较低|左上|右下|从.{0,20}到|首句|第[一二三123].{0,6}(句|泡)|→|随后|最后|顺序.{0,12}(为|是)|[上下]层', observed):
            errors.append('specific_speech_or_event_order_not_observed')
    if category == 'balloons_reading' and re.search(r'尾|说话人|归属|指向', source):
        if not re.search(r'指向|归于|归属|对应|分别|说话|发言|回应|提问|导航|播报', observed):
            errors.append('specific_speaker_assignment_not_observed')
    if re.search(r'(录音|声音|语音).{0,16}(尾|来源|设备|耳机)|尾.{0,16}(耳机|设备)|声尾', source):
        if not (re.search(r'录音|声音|语音|音轨|播报', text(check)) and re.search(r'归|指|连|来自|发出|出声|来源|设备|耳机', observed)):
            errors.append('specific_recorded_voice_source_not_checked')
    if re.search(r'已暂停|暂停状态|按停后|暂停动作之后|不在播放', source):
        if not re.search(r'已暂停|暂停状态|暂停后|停止播放|停播|按停|播放三角|三角.{0,12}暂停|播放键.{0,12}三角|三角.{0,12}播放键', observed):
            errors.append('specific_paused_state_not_observed')
    if re.search(r'柜台.{0,20}(角色|不露脸|店员)|不露脸呈现|无背景人物|只出.{0,10}角色', source):
        if not re.search(r'店员|收银|柜台.{0,12}人|路人|背景人物|只有.{0,12}人', observed):
            errors.append('specific_scene_actor_constraint_not_observed')
    # 多条旧断言合在一个历史detail中时，单个道具词相同不能覆盖整条复合断言。
    if len(source) > 90:
        important = [('暂停', r'暂停|停播|停止'), ('换装', r'衣装|校服|外套|衣服'), ('场景', r'教室|街道|店内|场景'),
                     ('持有', r'持有|拿|握|抱|托|携带'), ('时段', r'时段|天色|白天|夜|傍晚|光照')]
        for marker, pattern in important:
            if marker in source and not re.search(pattern, observed):
                errors.append('composite_source_clause_not_observed:' + marker)
    return errors


def anchor_options(old_text, assessment, check, source_checks=()):
    observed_group = text(assessment, ('location', 'observation'))
    observed_check = text(check)
    quoted = [s.strip('，。！？：；、,.!? ') for s in re.findall(r'[「『“‘]([^」』”’]+)[」』”’]', old_text)]
    options = list(dict.fromkeys([s for s in quoted if 2 <= len(s) <= 32] + list(ANCHORS)))
    return [a for a in options if a not in GENERIC and a in old_text and a in observed_group and a in observed_check
            and all(a in text(c) for c in source_checks)]


def native_hard_kind(iid, source):
    if iid not in NATIVE:
        return None
    if iid == 'DS20261126-05-P06' and re.search(r'倒计时|二十七|27.{0,4}分钟|分钟.{0,8}(跳|减)|跳时', source):
        return 'actual_timer_jump'
    if iid == 'DS20261126-05-P06' and re.search(r'桶.{0,12}橘|橘.{0,12}桶|[字文读].{0,12}橘|橘.{0,12}[字文读]|对白.{0,30}桶', source):
        return 'actual_orange_character'
    if iid == 'DS20261126-08-P02' and re.search(r'暂停|录制|进度|录.{0,3}放|红点|播放.{0,12}(状态|录|停)|状态.{0,12}播', source):
        return 'actual_record_play_state'
    if iid == 'DS20261126-09-P06' and re.search(r'我为|因为', source):
        return 'actual_because_character'
    if re.search(r'马尾|炸发|束根|发尾', source):
        return 'explicit_ponytail_invariant'
    return None


def native_resolution_kind(iid, issue, source):
    kind = native_hard_kind(iid, source)
    if not kind:
        return None, None
    policy = issue.get('source_policy_version') or issue.get('policy_version')
    if policy == POLICY and issue.get('severity') == 'advisory':
        return None, None  # 原本已明确为软项的记录不冒充真实硬伤。
    if (kind == 'explicit_ponytail_invariant' or
            policy == POLICY and issue.get('severity') == 'blocking'
            and issue.get('source_outcome') in {'fail', 'uncertain'}):
        return kind, None
    return None, 'native_hard_family_requires_original_actual_blocking_binding'


def noncritical_making_constraint(source):
    if re.search(r'用户明确|不可错|禁止|多肢|断肢|多手|第三只手|额外.{0,3}手|马尾|炸发|束根|眼色|错字|漏句|录音中|录制|倒计时|跳时|上下颠倒|因果矛盾', source):
        return None
    if re.search(r'尾尖|泡尾|对白尾|气泡尾|头旁|头部旁|头侧|脸旁|泡顶|气泡高度|纵向|递降|从上[往到]下|上至下|读位', source):
        return '非关键尾尖落点或气泡高度；以实际说话人及问答可读性判断，不要求复制原几何落点'
    if not re.search(r'台阶|导航|车首|高低|落差|指向.{0,4}墙|空间矛盾|方向相反', source) and re.search(r'右手|左手|自身.{0,3}[左右]|画[左右]|衣物右侧|真右袖', source):
        return '非剧情关键的手性、衣物左右或制作视角；以当前主要动作和物件关系是否可读判断'
    if re.search(r'下巴|神态|表情|气鼓鼓|搭.{0,3}肩|靠.{0,3}肩|肩侧|特写|机位|半身|全身入镜|踮脚', source):
        return '非关键姿势、表情或制作镜头；不要求把原分镜的一个手势精确复画'
    if re.search(r'第二.{0,3}扣眼|两截.{0,5}松线|两.{0,4}独立.{0,4}松线|两松线|方叠|方形折叠|袖子横铺|袖口横铺', source):
        return '非关键道具呈现或缝补细节；以白衫、松扣和缝补事件能否理解判断，不宣称细节已复原'
    if re.search(r'领结|内领|翻领|领饰|衣领', source) and not re.search(r'明确|禁止|不可|主要|不是.{0,8}校服', source):
        return '领饰、内领等次要衣装细节；主要身份与本篇衣装仍须有实际正面观察'
    return None


def group_evidence_candidate(issue, source_record, group, assessment, assessment_index, page_group, review, image, integration):
    """替代合同的条件候选：只用真实已登记组，不制造challenge check。"""
    expected = source_expectation(issue, source_record, integration)
    if (page_group['source_issue_to_group'].get(issue['issue_id']) != group['group_id']
            or sum(issue['issue_id'] in g['source_issue_ids'] for g in page_group['audit_groups_do_not_send_to_reviewer']) != 1):
        return None, ['registered_source_membership_not_unique']
    if (assessment.get('finding') not in {'not_present', 'present_nonblocking', 'uncertain'}
            or assessment.get('severity') not in {'advisory', 'blocking'}
            or assessment.get('finding') in {'present_nonblocking', 'uncertain'} and assessment.get('severity') != 'advisory'):
        return None, ['actual_registered_group_not_clearly_nonblocking']
    old_location = issue.get('location', '')
    if not overlap(old_location, assessment.get('location', '')):
        return None, ['actual_registered_group_scope_misses_old_location']
    # 复用已经实际记录的逐格观察补充对象证据；不另读图，不伪造challenge check。
    source_scope = panels(issue.get('location', '')) or set(group['panel_scope'] if isinstance(group['panel_scope'], list) else [])
    supporting = []
    for n, observation in enumerate(review.get('observations', [])):
        if not isinstance(observation, dict):
            continue
        number = observation.get('panel')
        if not source_scope or type(number) is int and number in source_scope:
            supporting.append({'index': n, 'record': observation})
    supporting_text = ' '.join(json.dumps(o['record'], ensure_ascii=False) for o in supporting)
    expanded = {**assessment, 'observation': str(assessment.get('observation') or '') + ' ' + supporting_text}
    # 这里只复用语义覆盖检查，不把组观察伪装成一条已存在的challenge_checks。
    semantic_view = {'question': group['neutral_question'], 'location': assessment.get('location', ''),
                     'observation': expanded['observation']}
    errors = coverage_errors(expected, old_location, expanded, semantic_view, group['category'])
    old_text = expected
    if old_text.lstrip().startswith('{'):
        try:
            embedded = json.loads(old_text)
            old_text = str(embedded.get('expected') or embedded.get('issue') or embedded.get('evidence') or expected)
        except (ValueError, AttributeError):
            pass
    object_text = old_text
    if group['category'] == 'balloons_reading' and re.search(r'尾|气泡|读序|顺序|高于|高度|递降', old_text):
        # 引号中的对白物件不是该气泡归属/读序旧项所要求观察的实体。
        object_text = re.sub(r'[「『“‘][^」』”’]*[」』”’]', '', old_text)
    observed = expanded['observation']
    detail_policy = noncritical_making_constraint(old_text)
    if detail_policy:
        ordinary_only = {'specific_two_hand_constraint_not_observed', 'specific_contact_constraint_not_observed'}
        if re.search(r'尾尖|落点|高度|纵向|递降', detail_policy):
            ordinary_only.add('specific_speech_or_event_order_not_observed')
        if re.search(r'缝补细节', detail_policy):
            ordinary_only.add('specific_count_or_uniqueness_not_observed')
        errors = [e for e in errors if e not in ordinary_only]
    # 针线盒的名字不是本条在验收针/缝线；避免复合词造成假对象缺失。
    if re.search(r'针线盒|铁盒', object_text):
        object_text = re.sub(r'针线盒|铁盒', '工具盒', object_text)
    required = {label: [term for term in terms if term in object_text] for label, terms in OBJECT_ALIASES.items()}
    required = {label: terms for label, terms in required.items() if terms}
    if '工具盒' in object_text:
        required['针线盒'] = ['针线盒/铁盒']
    if group['category'] == 'balloons_reading' and re.search(r'先|再|后|条|句|泡|说|读|高|排|上|下', object_text):
        required.setdefault('气泡与发言', ['预登记对白归属/读序约束'])
    mapped = {label: [term for term in OBJECT_ALIASES[label] if term in observed] for label in required}
    # 气泡尾贴脸/纵向高度属于旧表现约束时，保留来源，以实际归属/自然读序作新尺度判断。
    speech_alternative = (group['category'] == 'balloons_reading' and '气泡与发言' in required
                          and re.search(r'尾|气泡|读序|顺序|高于|高度|递降', old_text))
    missing = [label for label, terms in mapped.items() if not terms]
    if speech_alternative and not re.search(r'衣装|服装|校服|换装|内搭|应穿|保持.{0,8}(裙|裤|袜|外套)', old_text):
        missing = [label for label in missing if label not in {'手部', '脚与鞋袜', '主要衣装', '马尾', '桌椅'}]
    if missing:
        errors.append('specific_registered_object_not_observed:' + ','.join(missing))
    if detail_policy and group['category'] in {'anatomy_position', 'continuity_regression'} and re.search(r'托|举|捏|拿|伸|持|接|离开|查看|观看|拿着|走', observed):
        # 本条仅为旧制作姿势时，实际动作语义可证明手与道具互动，不要求出现“手部”二字。
        errors = [e for e in errors if e not in {'specific_registered_object_not_observed:手部'}]
    if not required and group['category'] == 'exact_text':
        words = [s for s in re.findall(r'[「『“‘]([^」』”’]+)[」』”’]', old_text) if s in observed]
        if words:
            required['必要文字'] = words
            mapped['必要文字'] = words
    if not required and not re.search(r'版式|分格|格数|两行|四行|2/2|\[2,\s*2\]', old_text):
        errors.append('specific_old_object_not_identified_for_group_route')
    if errors:
        return None, list(dict.fromkeys(errors))
    correspondences = [f"{label}：原文{','.join(required[label])}，本轮实见{','.join(terms)}" for label, terms in mapped.items() if terms]
    if not correspondences:
        correspondences = ['分格及事件阅读路径：依据本轮实际分格观察与该组阅读影响']
    why = f"预登记对象「{group['object']}」的本条约束已按对象及具体条件核对；" + '；'.join(correspondences)
    if detail_policy:
        why += f"；本条属于{detail_policy}。当前实际组观察及同次逐格观察表明{assessment['observation']}，不把旧姿势/落点是否精确复现当作新的硬项。"
    impact = (f"本条原约束为「{expected}」。当前同版实际组观察为「{assessment['observation']}」；"
              f"实际阅读影响为「{assessment['reader_impact']}」。按reader-impact-v1记为当前不阻断；原断言、raw评分及像素来源均保留，不声称像素返修。")
    if detail_policy:
        impact += f"本条具体按「{detail_policy}」处理；这不是声称旧制作手势/几何已被精确复画。"
    return {'policy_version': POLICY, 'severity': 'advisory', 'verified_version': image['version'],
        'verified_sha256': image['identity']['sha256'], 'evidence': review['evidence'], 'reader_impact': impact,
        'evidence_kind': 'registered_main_group', 'source_issue_id': issue['issue_id'],
        'source_group_id': group['group_id'], 'source_group_assessment_index': assessment_index,
        'source_group_registry': str((BASE / '主复核问题分组.json').relative_to(ROOT)),
        'group_finding': assessment['finding'], 'group_observation': assessment['observation'],
        'group_reader_impact': assessment['reader_impact'], 'group_severity': assessment['severity'],
        'per_issue_constraint': expected, 'per_issue_same_object_reason': why,
        'per_issue_reader_impact': impact, 'specific_coverage_facts': correspondences,
        'supporting_main_observations': supporting, 'reader_policy_making_detail_basis': detail_policy,
        'source_registered_panel_scope': group['panel_scope'], 'candidate_only': True,
        'conditional_on': 'strict_registered_main_group_validator_and_parent_per_issue_semantic_acceptance'}, []


def verified_native_resolution(root, item, card, image, main_review, page_group, issue, gate, integration):
    """复核父Agent已逐项核证的真硬伤；逐字来自实际check/面板观察，绝不转advisory。"""
    declaration = copy.deepcopy(item['resolution'])
    if (declaration.get('status') != 'resolved'
            or (declaration.get('verified_version'), declaration.get('verified_sha256')) != (card['version'], card['image_sha256'])):
        return None, ['accepted_native_resolution_not_bound_to_current_identity']
    path = (root / str(declaration.get('evidence') or '')).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None, ['accepted_native_resolution_actual_evidence_missing']
    actual, errors = bound_review(root, read(path), card, gate, integration)
    if errors or not actual or actual.get('outcome') != 'pass':
        return None, errors + ['accepted_native_resolution_not_actual_current_full_pass']
    indices = declaration.get('followup_check_indices')
    checks = actual.get('challenge_checks', [])
    if (not isinstance(indices, list) or not indices
            or any(type(n) is not int or n < 0 or n >= len(checks) or checks[n].get('result') != 'pass' for n in indices)):
        return None, ['accepted_native_resolution_specific_check_invalid']
    observation_index = declaration.get('source_observation_index')
    observations = actual.get('observations', [])
    panel = None
    if observation_index is not None:
        if type(observation_index) is not int or not isinstance(observations, list) or not 0 <= observation_index < len(observations):
            return None, ['accepted_native_resolution_panel_observation_invalid']
        panel = observations[observation_index]
    literal = ' '.join(str(checks[n].get('observation') or '') for n in indices) + ' ' + json.dumps(panel or {}, ensure_ascii=False)
    source = integration.text_of(issue)
    kind = native_hard_kind(card['image_id'], source)
    supported = {
        'actual_timer_jump': len(re.findall(r'\d{1,2}:\d{2}', literal)) >= 2,
        'actual_orange_character': '橘子' in literal and bool(re.search(r'读|写|名词|首字|全吃了', literal)),
        'actual_because_character': '因为我聪明' in literal,
        'actual_record_play_state': '播放' in literal and bool(re.search(r'没有.{0,20}录制|没有.{0,20}红点|已有音频|播放中', literal)),
    }.get(kind, False)
    if not supported:
        return None, ['accepted_native_resolution_specific_hard_facet_not_in_actual_check_or_panel']
    anchors = [a for a in ANCHORS if a in source and a in ' '.join(text(checks[n]) for n in indices) + json.dumps(panel or {}, ensure_ascii=False)]
    quoted = [s.strip('。！？，,.!? ') for s in re.findall(r'[「『“‘]([^」』”’]+)[」』”’]', str(issue.get('expected') or ''))]
    anchors = [s for s in quoted if len(s) >= 2 and s in literal] + anchors
    if not anchors:
        return None, ['accepted_native_resolution_same_object_anchor_missing']
    group_id = page_group['source_issue_to_group'].get(issue['issue_id'])
    assessments = main_review.get('legacy_issue_assessments', [])
    found = [(n, a) for n, a in enumerate(assessments) if a.get('group_id') == group_id] if group_id else []
    if not found:
        keywords = {'actual_timer_jump': r'显示|26:|倒计时|洗衣机', 'actual_orange_character': r'橘子',
                    'actual_because_character': r'对白|说话|气泡', 'actual_record_play_state': r'播放|录制|音频'}[kind]
        ranked = sorted(((len(re.findall(keywords, str(a.get('observation') or ''))), n, a) for n, a in enumerate(assessments)), reverse=True, key=lambda t: t[0])
        found = [(ranked[0][1], ranked[0][2])] if ranked and ranked[0][0] else []
    if not found:
        return None, ['accepted_native_resolution_current_main_object_group_missing']
    group_index, assessment = found[0]
    declaration.update(candidate_only=True, evidence_kind='verified_native_full_pass_resolution',
        source_issue_id=issue['issue_id'], native_hard_kind=kind, object_anchor=anchors[0],
        source_image_version=issue.get('source_image_version') or issue.get('version'),
        source_image_sha256=issue.get('source_image_sha256') or issue.get('source_sha256'),
        actual_cited_challenge_checks=[{'index': n, 'record': checks[n]} for n in indices],
        actual_cited_panel_observation={'index': observation_index, 'record': panel} if panel is not None else None,
        source_group_id=assessment['group_id'], source_group_assessment_index=group_index,
        source_group_evidence=main_review['evidence'], source_group_actual_observation=assessment['observation'],
        source_group_reader_impact=assessment['reader_impact'],
        object_match_reason=f"真实旧硬伤与实际新版完整pass核对同一「{anchors[0]}」；具体字形/状态来自所引check及明确的面板观察，不将main整体通过冒称逐字证据。",
        accepted_resolution_registry=str((BASE / '本轮真实硬伤修复核证.json').relative_to(ROOT)),
        source_true_hard_preserved=True)
    trial = copy.deepcopy(issue)
    trial['image_ids'] = [card['image_id']]
    trial.setdefault('resolutions', {})[card['image_id']] = declaration
    extra = Counter(gate.image_record_errors({'issues': [trial]}, image)) - Counter(gate.image_record_errors({'issues': []}, image))
    return (None, list(extra)) if extra else (declaration, [])


def candidate(issue, group_source, group, assessment, review, image, integration, gate, resolution=False):
    old_text = source_text(issue, group_source, integration)
    expected = source_expectation(issue, group_source, integration)
    failures = Counter()
    if assessment.get('finding') not in {'not_present', 'present_nonblocking', 'resolved'} or assessment.get('severity') not in {'advisory', 'blocking'}:
        return None, ['group_finding_not_explicitly_nonblocking']
    if assessment.get('finding') == 'present_nonblocking' and assessment.get('severity') != 'advisory':
        return None, ['present_group_still_marked_blocking']
    if resolution and assessment.get('finding') not in {'not_present', 'resolved'}:
        return None, ['native_true_hard_not_explicitly_absent_in_new_pixels']
    if resolution:
        match = re.search(r'(?:^|[-_])(v\d+)(?:[-_]|$)', str(issue.get('issue_id', '')))
        old_version = issue.get('source_image_version') or issue.get('version') or (match[1] if match else None)
        if old_version is None:
            return None, ['native_true_hard_source_version_not_bound']
        if old_version == image['version']:
            return None, ['native_true_hard_same_version_source_not_proven_repaired']
        old_sha = issue.get('source_image_sha256') or issue.get('source_sha256')
        if old_sha and old_sha == image['identity']['sha256']:
            return None, ['native_true_hard_source_pixels_unchanged']
    if not overlap(issue.get('location', ''), assessment.get('location', '')):
        return None, ['group_observation_does_not_cover_source_panel']
    for index, check in enumerate(review.get('challenge_checks', [])):
        if check.get('result') != 'pass' and check.get('severity') != 'advisory':
            continue
        if resolution:
            kind = native_hard_kind(image['image_id'], old_text)
            content, question = str(check.get('observation') or ''), text(check)
            explicit = {
                'actual_timer_jump': bool(re.search(r'倒计时|计时|显示屏|数字', question) and len(re.findall(r'\d{1,2}:\d{2}', content)) >= 2),
                'actual_orange_character': bool(re.search(r'文字|对白|字形|首字|名词|原文', question) and '橘子' in content and re.search(r'读|写|名词|首字|全吃了', content)),
                'actual_because_character': '因为我聪明' in content,
                'actual_record_play_state': bool(re.search(r'录制|录音|播放', question) and re.search(r'播放中|没有.{0,12}录制|没有.{0,12}录音红点|非录制|不是录制|已有音频', content)),
                'explicit_ponytail_invariant': bool(re.search(r'马尾|束根|发尾|炸发', content)),
            }.get(kind, False)
            if not explicit:
                failures['specific_native_hard_facet_not_observed_in_cited_check'] += 1
                continue
        anchors = anchor_options(old_text, assessment, check)
        if not anchors:
            failures['literal_anchor_missing_from_source_group_and_actual_check_observation'] += 1
            continue
        semantic_errors = coverage_errors(expected, issue.get('location', ''), assessment, check, group['category'])
        if semantic_errors:
            failures.update(semantic_errors)
            continue
        anchor = anchors[0]
        statement = ('本次同版实际完整主复核在该对象组未见原疑点' if assessment['finding'] == 'not_present' else
                     '本次同版实际完整主复核把该对象组所见判为不阻断阅读')
        declaration = {'policy_version': POLICY, 'verified_version': image['version'],
            'verified_sha256': image['identity']['sha256'], 'evidence': review['evidence'],
            'reader_impact': f"原项具体约束：{expected}；{statement}，实际所见：{assessment['observation']}；阅读影响：{assessment['reader_impact']}。此为当版依据的重新分级，不声称原像素已被返修。",
            'followup_check_indices': [index], 'object_anchor': anchor,
            'object_match_reason': f"原问题{issue['issue_id']}、主复核组{group['group_id']}和第{index}项实际检查共同记录「{anchor}」；原位置{issue.get('location', '')}，组实读位置{assessment.get('location', '')}；具体检查观察：{check['observation']}",
            'source_group_id': group['group_id'], 'source_group_evidence': review['evidence'],
            'source_group_finding': assessment['finding'], 'source_group_actual_observation': assessment['observation'],
            'source_group_original_severity': assessment['severity'],
            'source_group_reader_impact': assessment['reader_impact'], 'source_issue_id': issue['issue_id'],
            'source_issue_evidence': issue.get('evidence') or issue.get('source_record'), 'source_issue_expectation': expected,
            'zero_based_check_indices': True, 'candidate_only': True}
        if resolution:
            declaration['status'] = 'resolved'
            declaration['native_hard_kind'] = native_hard_kind(image['image_id'], old_text)
            declaration['source_image_version'] = old_version
            declaration['source_image_sha256'] = old_sha
            declaration['reader_impact'] = f"原硬伤具体约束：{expected}；本次新版本实际完整主复核对同一对象记录：{assessment['observation']}；阅读影响：{assessment['reader_impact']}。当前实读未见该硬伤；保留原失败及真实返修历史，不改成advisory。"
            errors = []  # 下游按现行image_record_errors的resolutions分支核验，不套用advisory合同。
        else:
            declaration['severity'] = 'advisory'
            errors = gate.reassessment_declaration_errors(declaration) + integration.validate_issue_decision(declaration, issue, image, [review], gate)
        if not errors:
            return declaration, []
        failures.update(errors)
    return None, sorted(failures) or ['no_specific_complete_check']


def projection(raw_image, card, dry_page, dots, main, readonly, gate, integration):
    """仅供合同核验的内存投影，保留真实旧记录；不写生产清单。"""
    image = copy.deepcopy(raw_image)
    image.update(version=card['version'], identity={'sha256': card['image_sha256'], 'bytes': card['bytes']})
    if readonly:
        batch = copy.deepcopy(dry_page['proposed_batch'])
        policy = copy.deepcopy(dry_page['proposed_policy_reassessment'])
        source_id = policy['source_batch_id']
        history = [b for b in image.get('review_batch_history', []) if b.get('batch_id') == source_id]
        source = next((b for b in history + [raw_image.get('review_batch', {})]
                       if b.get('batch_id') == source_id and (b.get('image_version'), b.get('image_sha256')) == (card['version'], card['image_sha256'])), None)
        if source is None:
            lineage = dry_page['source_lineage']
            evidence = lineage.get('evidence', {})
            if lineage.get('errors') or not evidence.get('reviews') or not evidence.get('repairs'):
                return image, ['readonly_source_snapshot_not_verified']
            # 复用已核验dry-run冻结源快照；不虚造无实读/返修来源的批次，也不回退耗用。
            source = {'batch_id': source_id, 'budget_id': policy['preserved_budget_id'],
                      'image_version': card['version'], 'image_sha256': card['image_sha256'],
                      'reconstruction_provenance': {'source_commit': lineage['source_commit'], 'evidence': evidence}}
        image['review_batch_history'] = [b for b in image.get('review_batch_history', []) if b.get('batch_id') != source_id] + [copy.deepcopy(source)]
        policy['repairs_used_before'] = sum(r.get('batch_id') == source_id and r.get('action') == 'repaired' for r in image.get('dot_repairs', []))
        image['policy_reassessment'] = policy
        image['review_batch'] = batch
    for row in dots:
        key = row.get('batch_id'), row.get('round')
        existing = [r for r in image.get('dot_reviews', []) if (r.get('batch_id'), r.get('round')) == key]
        if not existing:
            image.setdefault('dot_reviews', []).append(copy.deepcopy(row))
        elif any((r.get('image_version'), r.get('image_sha256'), r.get('evidence')) != (row.get('image_version'), row.get('image_sha256'), row.get('evidence')) for r in existing):
            return image, ['actual_round_conflict_in_current_manifest']
        if readonly and not any((r.get('batch_id'), r.get('round')) == key for r in image.get('dot_repairs', [])):
            image.setdefault('dot_repairs', []).append(integration.no_pixel_action(row))
    errors = []
    if readonly:
        errors += gate.pixel_reassessment_errors(image)
    if main:
        normalized = copy.deepcopy(main)
        normalized['reviewer'] = 'main'
        image['main_review'] = normalized
        errors += gate.main_review_errors(image)
    return image, errors


def soft_failure_candidates(iid, card, dots, image, existing, gate, integration):
    maps, accepted, failures = {}, {}, []
    if iid not in SOFT_FAILS:
        return maps, accepted, failures
    ordered = sorted(dots, key=lambda r: r['round'])
    for raw in ordered:
        if raw.get('outcome') not in {'fail', 'uncertain'}:
            continue
        blocked = [i for i in raw.get('issues', []) if i.get('severity') == 'blocking']
        source_checks = {n: c for n, c in enumerate(raw.get('challenge_checks', [])) if c.get('severity') == 'blocking' and c.get('result') in {'fail', 'uncertain'}}
        declarations, issue_gaps = {}, []
        for issue in blocked:
            issue_id = issue.get('issue_id')
            if not issue_id:
                issue_gaps.append({'issue_id': None, 'reasons': ['source_blocking_issue_id_missing']})
                continue
            explicit = existing.get(iid, {}).get(str(raw['round']), {}).get(issue_id)
            if explicit:
                trial = copy.deepcopy(raw)
                trial['blocking_reassessments'] = {issue_id: explicit}
                if len(blocked) == 1 and not gate.nonblocking_reassessment_errors(image, trial, ordered):
                    declarations[issue_id] = copy.deepcopy(explicit)
                    continue
            reasons = Counter()
            for follow in ordered:
                if (follow.get('outcome') != 'pass' or follow.get('round', 0) <= raw['round']
                        or follow.get('batch_id') != raw.get('batch_id')):
                    continue
                for n, check in enumerate(follow.get('challenge_checks', [])):
                    if check.get('result') != 'pass' and check.get('severity') != 'advisory':
                        continue
                    assessment = {'location': check.get('location', ''), 'observation': check.get('observation', ''),
                                  'reader_impact': check.get('reader_impact', ''), 'finding': 'present_nonblocking', 'severity': 'advisory'}
                    anchors = anchor_options(text(issue, ('location', 'observation', 'expected', 'detail', 'reader_impact')), assessment, check)
                    for anchor in anchors:
                        indices = [k for k, c in source_checks.items() if anchor in text(c) and overlap(issue.get('location', ''), c.get('location', ''))]
                        if not indices:
                            reasons['original_failed_check_has_no_same_literal_object'] += 1
                            continue
                        source = str(issue.get('expected') or issue.get('observation') or issue.get('reader_impact') or '')
                        gaps = coverage_errors(source, issue.get('location', ''), assessment, check, 'balloons_reading' if re.search(r'气泡|对白|顺序|读序', source) else 'continuity_regression', observation_scope_required=True)
                        if gaps:
                            reasons.update(gaps)
                            continue
                        declarations[issue_id] = {'policy_version': POLICY, 'severity': 'advisory', 'verified_version': card['version'],
                            'verified_sha256': card['image_sha256'], 'evidence': follow['evidence'],
                            'reader_impact': f"原失败具体疑点：{source}；后续同版实际完整检查记录：{check['observation']}；阅读影响：{check['reader_impact']}。保留原fail，不计作通过，不声称改过像素。",
                            'source_check_indices': indices, 'followup_check_indices': [n], 'object_anchor': anchor,
                            'object_match_reason': f"原问题、原失败检查{indices}及后续第{n}项具体检查均实际记载「{anchor}」，并核对相关格的位置及具体阅读约束。",
                            'source_issue_id': issue_id, 'source_failed_review_evidence': raw['evidence'], 'candidate_only': True}
                        break
                    if issue_id in declarations:
                        break
                if issue_id in declarations:
                    break
            if issue_id not in declarations:
                issue_gaps.append({'issue_id': issue_id, 'reasons': sorted(reasons) or ['later_same_pixel_specific_full_pass_evidence_missing']})
        trial = copy.deepcopy(raw)
        trial['blocking_reassessments'] = declarations
        errors = gate.nonblocking_reassessment_errors(image, trial, ordered)
        if not issue_gaps and not errors:
            maps[str(raw['round'])] = declarations
            accepted.update(declarations)
        else:
            failures.append({'round': raw['round'], 'evidence': raw['evidence'], 'issue_gaps': issue_gaps, 'strict_gate_errors': errors})
    return maps, accepted, failures


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--task', type=Path, default=BASE)
    parser.add_argument('--roster', type=Path, default=OUT / '当前确认74页清单.json')
    parser.add_argument('--candidate-output', type=Path)
    parser.add_argument('--verification-output', type=Path)
    args = parser.parse_args(argv)
    root, task = args.repo.resolve(), args.task.resolve()
    integration = import_file('per_issue_existing_integration', task / '整合清单重审.py')
    # 只缓存本次运行内未变的JSON；每次仍核dev/inode/size/mtime，校验逻辑与输入内容不变。
    original_read, read_cache = integration.read, {}
    def stable_read(path):
        actual = Path(path).resolve()
        stat = actual.stat()
        stamp = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
        previous = read_cache.get(actual)
        if previous is None or previous[0] != stamp:
            previous = stamp, original_read(actual)
            read_cache[actual] = previous
        return previous[1]
    integration.read = stable_read
    gate = integration.load_gate(root)
    roster = read(args.roster)
    groups = read(task / '主复核问题分组.json')
    dry = {p['image_id']: p for p in read(task / '清单整合dryrun.json')['pages']}
    data = read(root / 'OC_Twilight_Observer/04_制作/漫画生产清单.json')
    images = {i['image_id']: i for i in data['images']}
    issues = {i['issue_id']: i for i in data['issues']}
    source_reports = (list(task.glob('第*轮/DS*.json')) + list((task / '独立主复核').glob('DS*.json'))
                      + list((task / '补充完整核验').glob('DS*.json')))
    for p in source_reports:
        raw = read(p)
        for issue in raw.get('issues', []):
            if issue.get('issue_id'):
                row = issues.setdefault(issue['issue_id'], {**issue, 'evidence': raw.get('evidence') or str(p.relative_to(root)),
                    'image_ids': [raw['image_id']], 'version': raw.get('image_version'), 'source_sha256': raw.get('image_sha256')})
                row.setdefault('source_policy_version', raw.get('policy_version'))
                row.setdefault('source_outcome', raw.get('outcome'))
                row.setdefault('version', raw.get('image_version'))
                row.setdefault('source_sha256', raw.get('image_sha256'))
    old_decisions = read(task / '逐项重分级决定.json') if (task / '逐项重分级决定.json').is_file() else {}
    accepted_native_path = task / '本轮真实硬伤修复核证.json'
    accepted_native = read(accepted_native_path).get('actual_resolutions', []) if accepted_native_path.is_file() else []
    by_page = {p['image_id']: p for p in groups['pages']}
    result = {'schema': 'reader-impact.per-issue-candidate/v1', 'generated_at': datetime.now(timezone.utc).isoformat(),
        'mode': 'dry-run', 'historical_issue_reassessments': {}, 'blocking_reassessments': {}, 'issue_resolutions': {},
        'registered_group_reassessments_conditional': {},
        'notes': '候选未apply；不改原评分/原报告/像素/次数。not_present仅指当版实际观察未见原疑点，不等于原图曾返修。原组判断不能自动覆盖每条旧断言。'}
    pages, totals = [], defaultdict(Counter)
    for card in roster['pages']:
        iid = card['image_id']
        cohort = 'native' if iid in NATIVE else 'excluded_pending' if iid in EXCLUDED else 'readonly'
        page = {'image_id': iid, 'cohort': cohort, 'version': card['version'], 'image_sha256': card['image_sha256'],
                'source_issue_count': len(by_page[iid].get('source_issue_to_group', {})), 'qualified_main_pass': False,
                'main_errors': [], 'declaration_candidates': 0, 'source_issues': [], 'dot_evidence_errors': [],
                'soft_failure_reclassification': {}}
        dots = []
        for folder in sorted(task.glob('第*轮')):
            p = folder / (iid + '.json')
            if not p.is_file():
                continue
            raw = read(p)
            if (raw.get('image_version'), raw.get('image_sha256')) != (card['version'], card['image_sha256']):
                continue
            actual, errors = bound_review(root, raw, card, gate, integration)
            if errors:
                page['dot_evidence_errors'].append({'path': str(p.relative_to(root)), 'errors': errors})
            elif actual.get('review_phase') != 'main':
                if actual['evidence'] not in {r['evidence'] for r in dots}:
                    dots.append(actual)
        index = task / '独立主复核' / (iid + '.json')
        main_review = None
        if index.is_file():
            main_review, page['main_errors'] = bound_review(root, read(index), card, gate, integration)
            if main_review and main_review.get('outcome') != 'pass':
                page['main_errors'].append('main_actual_outcome_is_' + str(main_review.get('outcome')))
        else:
            page['main_errors'].append('current_main_index_not_available')
        if cohort == 'excluded_pending':
            page['main_errors'].append('explicitly_excluded_02_P03')
        image, projection_errors = projection(images[iid], card, dry[iid], dots, main_review, cohort == 'readonly', gate, integration)
        page['main_errors'] += projection_errors
        page['main_errors'] = list(dict.fromkeys(page['main_errors']))
        page['qualified_main_pass'] = main_review is not None and not page['main_errors']
        page['main_evidence'] = main_review.get('evidence') if main_review else None
        assessments = defaultdict(list)
        if main_review:
            for assessment in main_review.get('legacy_issue_assessments', []):
                assessments[assessment.get('group_id')].append(assessment)
        base_errors = Counter(gate.image_record_errors({'issues': []}, image))
        declarations, resolutions, group_declarations = {}, {}, {}
        for group in by_page[iid]['audit_groups_do_not_send_to_reviewer']:
            record_sources = {r['issue_id']: r for r in group['source_records']}
            for issue_id in group['source_issue_ids']:
                issue = issues.get(issue_id)
                row = {'issue_id': issue_id, 'source_group_id': group['group_id'], 'status': 'gap', 'reasons': []}
                if not page['qualified_main_pass']:
                    row['reasons'] = ['qualified_current_complete_main_pass_missing']
                elif issue is None:
                    row['reasons'] = ['source_issue_not_found']
                elif len(assessments[group['group_id']]) != 1:
                    row['reasons'] = ['main_group_assessment_missing_or_duplicate']
                else:
                    hard, binding_error = native_resolution_kind(iid, issue, source_text(issue, record_sources[issue_id], integration))
                    declaration = None
                    if binding_error:
                        row['reasons'] = [binding_error]
                    else:
                        declaration, row['reasons'] = candidate(issue, record_sources[issue_id], group, assessments[group['group_id']][0], main_review, image, integration, gate, resolution=bool(hard))
                    if declaration:
                        projected_issue = copy.deepcopy(issue)
                        projected_issue['image_ids'] = [iid]
                        projected_issue.setdefault('resolutions' if hard else 'reassessments', {})[iid] = declaration
                        extra = Counter(gate.image_record_errors({'issues': [projected_issue]}, image)) - base_errors
                        if extra:
                            row['reasons'] = list(extra)
                        else:
                            row['status'] = 'strict_resolution_candidate' if hard else 'strict_candidate'
                            row['strict_validation'] = ({'resolution_identity_and_evidence_errors': [],
                                'image_record_resolution_additional_errors': [], 'advisory_contract_applied': False,
                                'production_image_gate_claimed': False} if hard else
                                {'reassessment_declaration_errors': [], 'validate_issue_decision_errors': [],
                                 'image_record_additional_issue_errors': [], 'production_image_gate_claimed': False})
                            (resolutions if hard else declarations)[issue_id] = declaration
                    if row['status'] == 'gap' and not hard and not binding_error:
                        assessment = assessments[group['group_id']][0]
                        assessment_index = next(n for n, a in enumerate(main_review['legacy_issue_assessments']) if a is assessment)
                        alternative, alternatives_errors = group_evidence_candidate(issue, record_sources[issue_id], group, assessment,
                            assessment_index, by_page[iid], main_review, image, integration)
                        row['registered_group_semantic_errors'] = alternatives_errors
                        if alternative:
                            contract_errors = integration.validate_issue_decision(alternative, issue, image, [main_review], gate)
                            row['registered_group_contract_errors'] = contract_errors
                            if not contract_errors:
                                group_declarations[issue_id] = alternative
                                row['gap_class'] = ('old_making_detail_nonblocking_supported_by_actual_read'
                                    if alternative.get('reader_policy_making_detail_basis') else
                                    'literal_contract_only_registered_group_observation_covers_constraint')
                                row['alternative_status'] = 'registered_group_candidate_pending_parent_semantic_acceptance'
                            else:
                                row['gap_class'] = 'registered_group_semantics_supported_but_contract_rejected'
                        else:
                            row['gap_class'] = 'specific_old_constraint_or_object_not_observed'
                page['source_issues'].append(row)
        native_extra = []
        if cohort == 'native':
            known = set(by_page[iid]['source_issue_to_group'])
            for issue_id, issue in issues.items():
                if issue_id in known or iid not in issue.get('image_ids', []) or not native_hard_kind(iid, integration.text_of(issue)):
                    continue
                row = {'issue_id': issue_id, 'status': 'gap', 'reasons': []}
                if not page['qualified_main_pass']:
                    row['reasons'] = ['qualified_current_complete_main_pass_missing']
                else:
                    hard, binding_error = native_resolution_kind(iid, issue, integration.text_of(issue))
                    if binding_error or not hard:
                        row['reasons'] = [binding_error or 'source_is_not_confirmed_actual_native_hard_failure']
                        native_extra.append(row)
                        continue
                    reasons = Counter()
                    for group in by_page[iid]['audit_groups_do_not_send_to_reviewer']:
                        found = assessments[group['group_id']]
                        if len(found) != 1:
                            continue
                        declaration, gaps = candidate(issue, issue, group, found[0], main_review, image, integration, gate, resolution=True)
                        reasons.update(gaps)
                        if not declaration:
                            continue
                        trial = copy.deepcopy(issue)
                        trial['image_ids'] = [iid]
                        trial.setdefault('resolutions', {})[iid] = declaration
                        extra = Counter(gate.image_record_errors({'issues': [trial]}, image)) - base_errors
                        if not extra:
                            resolutions[issue_id] = declaration
                            row.update(status='strict_resolution_candidate', source_group_id=group['group_id'],
                                strict_validation={'resolution_identity_and_evidence_errors': [],
                                    'image_record_resolution_additional_errors': [], 'advisory_contract_applied': False,
                                    'production_image_gate_claimed': False})
                            break
                        reasons.update(extra)
                    if row['status'] == 'gap':
                        row['reasons'] = sorted(reasons) or ['native_true_hard_specific_group_and_check_proof_missing']
                native_extra.append(row)
        page['native_true_hard_extra_issues'] = native_extra
        page['accepted_native_resolution_errors'] = []
        if cohort == 'native' and page['qualified_main_pass']:
            for item in accepted_native:
                if item.get('image_id') != iid:
                    continue
                issue = issues.get(item.get('issue_id'))
                if issue is None:
                    page['accepted_native_resolution_errors'].append({'issue_id': item.get('issue_id'), 'errors': ['accepted_native_source_issue_missing']})
                    continue
                declaration, errors = verified_native_resolution(root, item, card, image, main_review, by_page[iid], issue, gate, integration)
                if errors:
                    page['accepted_native_resolution_errors'].append({'issue_id': issue['issue_id'], 'errors': errors})
                    resolutions.pop(issue['issue_id'], None)
                    continue
                resolutions[issue['issue_id']] = declaration
                for row in page['source_issues'] + native_extra:
                    if row['issue_id'] == issue['issue_id']:
                        row.update(status='strict_resolution_candidate', reasons=[],
                            strict_validation={'accepted_native_full_pass_actual_check_and_panel_errors': [],
                                'image_record_resolution_additional_errors': [], 'advisory_contract_applied': False,
                                'production_image_gate_claimed': False})
        soft_map, soft_historical, soft_gaps = soft_failure_candidates(iid, card, dots, image, old_decisions.get('blocking_reassessments', {}), gate, integration)
        if soft_map:
            result['blocking_reassessments'][iid] = soft_map
            declarations.update(soft_historical)
        page['soft_failure_reclassification'] = {'strict_round_candidates': sorted(soft_map), 'strict_round_gaps': soft_gaps,
                                                'raw_failed_outcomes_unchanged': True, 'failed_rounds_count_as_passes': False}
        if declarations:
            result['historical_issue_reassessments'][iid] = declarations
        if resolutions:
            result['issue_resolutions'][iid] = resolutions
        if group_declarations:
            result['registered_group_reassessments_conditional'][iid] = group_declarations
        page['declaration_candidates'] = sum(r['status'] in {'strict_candidate', 'strict_resolution_candidate'} for r in page['source_issues'])
        page['resolution_candidates'] = len(resolutions)
        page['registered_group_conditional_candidates'] = len(group_declarations)
        totals[cohort].update(pages=1, qualified_main_passes=int(page['qualified_main_pass']), source_issues=page['source_issue_count'],
                             strict_historical_candidates=page['declaration_candidates'], strict_resolution_candidates=len(resolutions),
                             registered_group_conditional_candidates=len(group_declarations), soft_fail_round_candidates=len(soft_map))
        page['gap_counts'] = dict(Counter(reason for r in page['source_issues'] for reason in r['reasons']))
        pages.append(page)
    gap_classes, remaining_reasons, conditional_classes = Counter(), Counter(), Counter()
    for page in pages:
        for row in page['source_issues']:
            if row.get('alternative_status'):
                conditional_classes[row.get('gap_class', 'registered_group_candidate')] += 1
                continue
            if row['status'] != 'gap':
                continue
            errors = row.get('registered_group_semantic_errors') or row['reasons']
            if page['cohort'] == 'excluded_pending':
                gap_class = 'explicitly_excluded_02_P03'
            elif row.get('registered_group_contract_errors'):
                gap_class = 'group_semantics_supported_but_contract_rejected'
            elif any('object_not_identified' in e or 'object_not_observed' in e for e in errors):
                gap_class = 'text_object_matching_needs_parent_review_not_a_new_visual_failure'
            elif any('scope' in e or 'panel' in e for e in errors):
                gap_class = 'old_location_or_scope_mapping_needs_parent_review'
            elif any('native_hard_family' in e for e in errors):
                gap_class = 'legacy_native_family_requires_policy_and_source_classification'
            else:
                gap_class = 'specific_old_condition_not_recorded_or_uncertain'
            row['remaining_gap_class'] = gap_class
            gap_classes[gap_class] += 1
            remaining_reasons.update(errors)
    soft_brief = []
    for page in pages:
        for gap in page['soft_failure_reclassification']['strict_round_gaps']:
            path = root / gap['evidence']
            raw = read(path)
            blocked_checks = [{'index': n, 'question': c.get('question'), 'location': c.get('location'), 'observation': c.get('observation')}
                for n, c in enumerate(raw.get('challenge_checks', []))
                if c.get('severity') == 'blocking' and c.get('result') in {'fail', 'uncertain'}]
            later = []
            for folder in sorted(task.glob('第*轮')):
                p = folder / (page['image_id'] + '.json')
                if not p.is_file():
                    continue
                r = read(p)
                if (r.get('outcome') == 'pass' and r.get('round', 0) > raw['round']
                    and (r.get('image_version'), r.get('image_sha256')) == (page['version'], page['image_sha256'])):
                    later.append({'round': r['round'], 'evidence': r['evidence']})
            reasons = sorted({reason for i in gap['issue_gaps'] for reason in i['reasons']})
            soft_brief.append({'image_id': page['image_id'], 'source_round': gap['round'], 'source_blocking_checks': blocked_checks,
                'later_actual_passes': later, 'missing_exact_binding': reasons,
                'parent_handled_registry': str((task / '新增误审逐项处置.json').relative_to(root)) if (task / '新增误审逐项处置.json').is_file() else None,
                'brief': f"{page['image_id']} R{gap['round']}：源blocking checks {[c['index'] for c in blocked_checks]}；后续真实pass轮 {[r['round'] for r in later]}；本工具未生成合法映射的原因：{','.join(reasons)}。父Agent另有逐项处置时以其严格核验决定为准，原fail不变。"})
    summary = {'cohorts': {k: dict(v) for k, v in totals.items()},
               'strict_historical_candidates': sum(p['declaration_candidates'] for p in pages),
               'historical_source_issues': sum(p['source_issue_count'] for p in pages),
               'soft_failure_round_candidates': sum(len(p['soft_failure_reclassification']['strict_round_candidates']) for p in pages),
               'native_true_hard_resolution_candidates': sum(len(v) for v in result['issue_resolutions'].values()),
               'registered_group_conditional_candidates': sum(len(v) for v in result['registered_group_reassessments_conditional'].values()),
               'conditional_support_classes': dict(conditional_classes),
               'remaining_registered_source_issues': sum(gap_classes.values()), 'remaining_gap_classes': dict(gap_classes),
               'production_manifest_modified': False, 'raw_reviews_modified': False, 'image_reads': 0, 'model_calls': 0,
               'all_candidates_require_parent_per_issue_acceptance': True}
    verification = {'schema': 'reader-impact.per-issue-verification/v1', 'generated_at': result['generated_at'], 'summary': summary,
        'input_roster': str(args.roster.resolve()), 'source_group_count': groups['summary']['check_groups'],
        'strict_validation_contract': ['immutable evidence identity, complete current actual pass, original single-image receipt',
            'current batch independent main projection passes main_review_errors; normalization reviewer=main is in-memory only',
            'same literal object in old issue, actual group observation and cited challenge observation; source panel and constraint coverage',
            'reassessment_declaration_errors + existing validate_issue_decision + image_record_errors added-issue difference',
            'soft rawfail declarations additionally pass unchanged nonblocking_reassessment_errors for full original blocking coverage'],
        'projection_limits': 'readonly合同投影复用已核验dryrun的非空真实源快照及现行实际返修计数；未重新执行来源重建、未改manifest，未宣称完整image_gate通过。',
        'gap_policy': '字面anchor、计数、手数、逐字内容或空间等具体观察不足时只报缺口；不把not_present组判断或整体pass扩展为未核实的逐项结论。',
        'remaining_gap_reason_counts': dict(remaining_reasons), 'new_raw_fail_unmapped_brief': soft_brief,
        'remaining_review_instruction': '剩余为父Agent据现有证据逐项裁定或明确挂起；这些文本映射缺口不等同新增视觉失败，不自动触发改图或额外模型审读。',
        'read_cache': 'only_this_run; unchanged dev/inode/size/mtime_ns; no validator or stored evidence modified',
        'pages': pages}
    for filename, payload in ((args.candidate_output or task / '逐问题依据候选.json', result),
                              (args.verification_output or task / '逐问题依据核验.json', verification)):
        path = Path(filename).resolve()
        if path not in {(task / '逐问题依据候选.json').resolve(), (task / '逐问题依据核验.json').resolve()}:
            raise ValueError('输出限于本任务两份候选/核验文件')
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    main()
