# -*- coding: utf-8 -*-
"""HTTP 层回归用例：会话/权限/上传/状态/金额/合同/并发/审计。

约定：check(..., xfail='P0-01') 表示该用例断言的是「正确行为」，当前预期失败，
对应 docs/qa-baseline.md 的缺陷编号；缺陷修复后会变为 XPASS，提示更新基线。
"""
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
from collections import Counter

import requests

import qa_common as C
from qa_common import check, q, q1, d2, PROJECT_ROOT, SAMPLE_TXT

DB = None
BASE = None
APP = None
UPLOAD_DIR = None


# ---------- 辅助 ----------

def node_ids(pid, nt=None):
    if nt:
        return [row[0] for row in q(DB, 'SELECT id FROM payment_nodes WHERE project_id=? AND node_type=? ORDER BY item_id,id', (pid, nt))]
    return [row[0] for row in q(DB, 'SELECT id FROM payment_nodes WHERE project_id=? ORDER BY item_id,id', (pid,))]


def item_ids(pid):
    return [r[0] for r in q(DB, 'SELECT id FROM project_items WHERE project_id=? ORDER BY id', (pid,))]


CH_TOKEN_RE = re.compile(r'name="confirm_token" value="([^"]+)"')


def contract_change(sess, pid, totals, confirm=True):
    """逐科目合同变更（CR-04）：totals 为 ``{item_id: 新总额}``。

    confirm=True 时自动从差异确认页取一次性 token 二次提交；
    返回 (第一次响应, 二次响应或 None)。
    """
    data = {'item_total_%d' % iid: str(v) for iid, v in totals.items()}
    r1 = C.post(sess, BASE, '/projects/%d/contract-change' % pid, data)
    if not confirm:
        return r1, None
    m = CH_TOKEN_RE.search(r1.text or '')
    if not m:
        return r1, None
    data['confirm_token'] = m.group(1)
    return r1, C.post(sess, BASE, '/projects/%d/contract-change' % pid, data)


def create_project(sess, no, name, items, remark='', ratios=None, warranty_months=None):
    """新建项目（CR-04：4 个节点比例必填、无默认值；CR-05：质保期按月可配置）。"""
    data = {'project_no': no, 'name': name, 'remark': remark,
            'item_name': [i[0] for i in items],
            'tax_rate': [i[3] if len(i) > 3 else '6%' for i in items],
            'original_amount': [i[1] for i in items]}
    if warranty_months is not None:
        data['warranty_months'] = str(warranty_months)
    data.update(ratios or C.RATIO_FORM)
    if 'node_types' not in data:
        # 自定义 ratios 时按实际填写的比例反推勾选集合（CR-07 ②）
        data['node_types'] = [k[len('ratio_'):] for k in data if k.startswith('ratio_')]
    r = C.post(sess, BASE, '/projects/new', data)
    loc = r.headers.get('Location', '')
    return r, (int(loc.rstrip('/').split('/')[-1]) if r.status_code == 302 and '/projects/' in loc else None)


def upload(sess, path, name):
    with open(path, 'rb') as f:
        r = C.post(sess, BASE, '/contracts/upload', files={'file': (name, f)})
    loc = r.headers.get('Location', '')
    ct = int(loc.rstrip('/').split('/')[-2]) if '/confirm' in loc else None
    return r, ct


def confirm_ct(sess, ct, data):
    return C.post(sess, BASE, '/contracts/%d/confirm' % ct, data)


def run_threads(n, fn):
    barrier = threading.Barrier(n)
    out = []
    lock = threading.Lock()

    def worker(i):
        sess, _ = C.login(BASE, 'admin', 'admin123')
        barrier.wait()
        try:
            res = fn(sess, i)
        except Exception as e:
            res = ('EXC', repr(e))
        with lock:
            out.append(res)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def section(title, fn):
    print('\n' + title)
    try:
        fn()
    except Exception as e:  # 单个分组异常不阻断后续
        import traceback
        traceback.print_exc()
        check('用例框架', '%s 执行异常' % title, False, repr(e))


# ---------- 分组 ----------

def _sessions():
    s_admin, r = C.login(BASE, 'admin', 'admin123')
    check('会话', '管理员登录跳转项目列表', r.status_code == 302 and '/projects' in r.headers.get('Location', ''))
    sc = r.headers.get('Set-Cookie', '')
    check('会话', '会话 Cookie 含 HttpOnly', 'HttpOnly' in sc, sc)
    check('会话', '会话 Cookie 含 HttpOnly/SameSite/过期时间',
          ('HttpOnly' in sc) and ('SameSite' in sc) and ('Expires' in sc or 'Max-Age' in sc),
          sc + ' → 缺 SameSite/过期')

    s_wrong = requests.Session()
    rw = s_wrong.post(BASE + '/login', data={'username': 'admin', 'password': 'bad'}, allow_redirects=False)
    rw2 = s_wrong.get(BASE + '/projects', allow_redirects=False)
    check('会话', '错误密码不建立会话', rw.status_code == 200 and rw2.status_code == 302,
          'code=%s 后续=%s' % (rw.status_code, rw2.status_code))

    # 登录限速（4b）：显式开启限速的客户端 + 专用账号验证
    C.post(s_admin, BASE, '/admin/users/new',
           {'username': 'qa_lock1', 'display_name': 'QA限速', 'password': 'Qa#123456', 'role': 'viewer'})
    tc_lock = _cfg_client(LOGIN_THROTTLE_ENABLED=True)
    for _ in range(5):
        tc_lock.post('/login', data={'username': 'qa_lock1', 'password': 'wrong'}, follow_redirects=False)
    r_lock = tc_lock.post('/login', data={'username': 'qa_lock1', 'password': 'Qa#123456'},
                          follow_redirects=False)
    _lock_body = r_lock.get_data(as_text=True)
    check('会话', '连续失败后应锁定/延迟',
          r_lock.status_code == 200 and any(k in _lock_body for k in ('锁定', '稍后', '尝试')),
          'code=%s' % r_lock.status_code)

    bad = []
    for path in ['/projects', '/reports', '/contracts', '/projects/1', '/admin/users',
                 '/projects/1/edit', '/contracts/1/raw']:
        rr = requests.get(BASE + path, allow_redirects=False)
        if not (rr.status_code in (301, 302) and '/login' in rr.headers.get('Location', '')):
            bad.append('%s->%s' % (path, rr.status_code))
    check('会话', '未登录访问受保护页面全部重定向', not bad, bad)

    # 登出方式兼容批次 4a 前后：新行为为 POST，旧行为为 GET
    rp = s_admin.post(BASE + '/logout', allow_redirects=False)
    if rp.status_code in (403, 405, 404):
        s_admin.get(BASE + '/logout', allow_redirects=False)
    rr = s_admin.get(BASE + '/projects', allow_redirects=False)
    check('会话', '登出后受保护页面重定向', rr.status_code == 302)
    return s_admin


def _permissions(s_admin):
    # 准备数据
    _, pid_a = create_project(s_admin, 'QA-A', 'QA权限-经办项目', [('QA设备费', '100000', '20000')])
    _, pid_b = create_project(s_admin, 'QA-B', 'QA-待经办删除项目', [('QA科目B', '1000', '0')])
    _, pid_c = create_project(s_admin, 'QA-C', 'QA-状态流转项目', [('QA科目C', '10000', '0')])
    _, pid_d = create_project(s_admin, 'QA-D', 'QA-待管理员删除项目', [('QA科目D', '1000', '0')])
    _, ct1 = upload(s_admin, SAMPLE_TXT, '合同样例-设备采购.txt')
    node_a_first = node_ids(pid_a, 'first')[0]

    # --- viewer ---
    s_view, rv = C.login(BASE, 'viewer', '123456')
    check('权限', 'viewer 登录成功', rv.status_code == 302)
    for p in ['/projects', '/projects/%d' % pid_a, '/reports',
              '/contracts/%d/confirm' % ct1, '/contracts/%d/raw' % ct1]:
        rr = s_view.get(BASE + p, allow_redirects=False)
        check('权限', 'viewer 只读页面 %s' % p, rr.status_code == 200, 'code=%s' % rr.status_code)
    for p in ['/projects/new', '/projects/%d/edit' % pid_a, '/admin/users']:
        rr = s_view.get(BASE + p, allow_redirects=False)
        check('权限', 'viewer GET %s 被拒' % p, rr.status_code == 302)
    rr = s_view.get(BASE + '/contracts', allow_redirects=False)
    check('权限', 'viewer 访问 /contracts 被拒（403，CR-07 §6）',
          rr.status_code == 403, 'code=%s' % rr.status_code)
    proj_cnt = q1(DB, 'SELECT COUNT(*) FROM projects')
    rr = C.post(s_view, BASE, '/projects/new', {'project_no': 'QA-VIEW-NEW', 'name': 'x', 'item_name': ['a'], 'original_amount': ['1']})
    check('权限', 'viewer 建项目被拒', rr.status_code == 302 and q1(DB, 'SELECT COUNT(*) FROM projects') == proj_cnt)
    rr = C.post(s_view, BASE, '/projects/%d/edit' % pid_a, {'name': 'VIEWER改名'})
    check('权限', 'viewer 编辑项目被拒', q1(DB, 'SELECT name FROM projects WHERE id=?', (pid_a,)) == 'QA权限-经办项目')
    ic0 = q1(DB, 'SELECT COUNT(*) FROM project_items WHERE project_id=?', (pid_a,))
    rr = C.post(s_view, BASE, '/projects/%d/items' % pid_a, {'item_name': '越权科目', 'original_amount': '1'})
    check('权限', 'viewer 添加科目被拒', q1(DB, 'SELECT COUNT(*) FROM project_items WHERE project_id=?', (pid_a,)) == ic0)
    rr = C.post(s_view, BASE, '/projects/%d/delete' % pid_a)
    check('权限', 'viewer 删除项目被拒', q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (pid_a,)) == 1)
    st0 = q1(DB, 'SELECT status FROM payment_nodes WHERE id=?', (node_a_first,))
    rr = C.post(s_view, BASE, '/nodes/%d/update' % node_a_first, {'action': 'pay', 'paid_amount': '1'})
    check('权限', 'viewer 付款操作被拒且未落库',
          q1(DB, 'SELECT status FROM payment_nodes WHERE id=?', (node_a_first,)) == st0)
    for path, data, name in [
        ('/projects/%d/acceptance' % pid_a, {'acceptance_date': '2026-03-10'}, '验收登记'),
        ('/projects/%d/trial' % pid_a, {'trial_date': '2026-01-15'}, '试运行登记'),
        ('/projects/%d/status' % pid_a, {'status': '已归档'}, '改项目状态'),
    ]:
        rr = C.post(s_view, BASE, path, data)
        check('权限', 'viewer %s被拒' % name, rr.status_code == 302)
    cc0 = q1(DB, 'SELECT COUNT(*) FROM contract_files')
    with open(SAMPLE_TXT, 'rb') as f:
        rr = C.post(s_view, BASE, '/contracts/upload', files={'file': ('v.txt', f)})
    check('权限', 'viewer 上传合同被拒', q1(DB, 'SELECT COUNT(*) FROM contract_files') == cc0)
    pc0 = q1(DB, 'SELECT COUNT(*) FROM projects')
    rr = confirm_ct(s_view, ct1, {'project_no': 'QA-VIEW-CT', 'contract_name': 'x', 'original_amount': '1',
                                  'ratio_first': '100', 'ratio_progress': '0', 'ratio_acceptance': '0', 'ratio_warranty': '0'})
    check('权限', 'viewer 合同确认生成被拒', q1(DB, 'SELECT COUNT(*) FROM projects') == pc0)
    uc0 = q1(DB, 'SELECT COUNT(*) FROM users')
    rr = C.post(s_view, BASE, '/admin/users/new', {'username': 'qa_v_u', 'display_name': 'x', 'password': 'x', 'role': 'admin'})
    check('权限', 'viewer 新建用户被拒', q1(DB, 'SELECT COUNT(*) FROM users') == uc0)
    rr = C.post(s_view, BASE, '/admin/users/2/delete')
    check('权限', 'viewer 删除用户被拒', q1(DB, 'SELECT COUNT(*) FROM users WHERE id=2') == 1)

    # --- operator ---
    s_op, rop = C.login(BASE, 'jbr', '123456')
    check('权限', 'operator 登录成功', rop.status_code == 302)
    for p in ['/projects/new', '/projects/%d/edit' % pid_a]:
        rr = s_op.get(BASE + p, allow_redirects=False)
        check('权限', 'operator GET %s 允许' % p, rr.status_code == 200)
    rr = s_op.get(BASE + '/admin/users', allow_redirects=False)
    check('权限', 'operator 访问用户管理被拒', rr.status_code == 302)
    ic0 = q1(DB, 'SELECT COUNT(*) FROM project_items WHERE project_id=?', (pid_a,))
    item_data = {'item_name': '经办添加科目', 'tax_rate': '6%', 'original_amount': '5000'}
    item_data.update(C.RATIO_FORM)  # CR-04：新增科目也要填 4 个比例
    C.post(s_op, BASE, '/projects/%d/items' % pid_a, item_data)
    check('权限', 'operator 添加科目允许', q1(DB, 'SELECT COUNT(*) FROM project_items WHERE project_id=?', (pid_a,)) == ic0 + 1)
    node_a_prog = node_ids(pid_a, 'progress')[0]
    C.post(s_op, BASE, '/nodes/%d/update' % node_a_prog, {'action': 'apply', 'apply_amount': '1000'})
    C.post(s_op, BASE, '/nodes/%d/update' % node_a_prog, {'action': 'invoice', 'invoice_amount': '1000', 'invoice_no': 'FP-QA-OP'})
    rr = C.post(s_op, BASE, '/nodes/%d/update' % node_a_prog, {'action': 'pay', 'paid_amount': '1000', 'pay_date': '2026-10-20'})
    check('权限', 'operator 申请→发票→付款允许（CR-04 三维，部分付款）',
          q1(DB, 'SELECT status FROM payment_nodes WHERE id=?', (node_a_prog,)) == '部分付款'
          and d2(q1(DB, 'SELECT applied_amount FROM payment_nodes WHERE id=?', (node_a_prog,))) == d2('1000')
          and d2(q1(DB, 'SELECT invoice_amount FROM payment_nodes WHERE id=?', (node_a_prog,))) == d2('1000')
          and d2(q1(DB, 'SELECT paid_amount FROM payment_nodes WHERE id=?', (node_a_prog,))) == d2('1000'))
    C.post(s_op, BASE, '/projects/%d/trial' % pid_a, {'trial_date': '2026-01-15'})
    C.post(s_op, BASE, '/projects/%d/acceptance' % pid_a, {'acceptance_date': '2026-03-10'})
    check('权限', 'operator 试运行/验收登记允许',
          str(q1(DB, 'SELECT acceptance_date FROM projects WHERE id=?', (pid_a,))) == '2026-03-10')
    C.post(s_op, BASE, '/projects/%d/status' % pid_a, {'status': '已归档'})
    check('权限', 'operator 走专用状态路由被拒（管理员专属）',
          q1(DB, 'SELECT status FROM projects WHERE id=?', (pid_a,)) != '已归档')
    rc0 = q1(DB, 'SELECT COUNT(*) FROM contract_files')
    _, ct_op = upload(s_op, SAMPLE_TXT, 'op合同.txt')
    check('权限', 'operator 上传合同被拒（CR-07 §6：入口仅 admin）',
          ct_op is None and q1(DB, 'SELECT COUNT(*) FROM contract_files') == rc0,
          'ct=%s' % ct_op)
    rr = s_op.get(BASE + '/contracts', allow_redirects=False)
    check('权限', 'operator 访问 /contracts 被引导到新建项目页（302）',
          rr.status_code == 302 and '/projects/new' in rr.headers.get('Location', ''),
          'code=%s loc=%s' % (rr.status_code, rr.headers.get('Location', '')))
    rr = C.post(s_op, BASE, '/contracts/shots', {})
    check('权限', 'operator 上传关键截图被拒（CR-07 §6：仅 admin）',
          rr.status_code == 302,
          'code=%s' % rr.status_code)
    # 越权 1：经办人删除项目
    C.post(s_op, BASE, '/projects/%d/delete' % pid_b)
    check('权限', '经办人不应能删除项目（README 未授权）',
          q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (pid_b,)) == 1,
          '项目已被经办人删除')
    # 越权 2：经办人经编辑页改状态
    before = q1(DB, 'SELECT status FROM projects WHERE id=?', (pid_a,))
    C.post(s_op, BASE, '/projects/%d/edit' % pid_a, {'name': 'QA权限-经办项目', 'status': '已归档', 'remark': ''})
    after = q1(DB, 'SELECT status FROM projects WHERE id=?', (pid_a,))
    check('权限', '经办人不应能经编辑页改项目状态', after == before,
          '状态 %s→%s' % (before, after))
    C.post(s_admin, BASE, '/projects/%d/edit' % pid_a, {'name': 'QA权限-经办项目', 'status': '进行中', 'remark': ''})

    # --- admin ---
    rr = s_admin.get(BASE + '/admin/users')
    check('权限', 'admin 用户管理允许', rr.status_code == 200)
    uc0 = q1(DB, 'SELECT COUNT(*) FROM users')
    C.post(s_admin, BASE, '/admin/users/new', {'username': 'qa_test_u', 'display_name': 'QA测试用户', 'password': 'Qa#123456', 'role': 'viewer'})
    check('权限', 'admin 新建用户允许', q1(DB, 'SELECT COUNT(*) FROM users') == uc0 + 1)
    uid = q1(DB, 'SELECT id FROM users WHERE username=?', ('qa_test_u',))
    C.post(s_admin, BASE, '/admin/users/%d/delete' % uid)
    check('权限', '删除用户需二次确认（无 confirm 不删）',
          q1(DB, 'SELECT COUNT(*) FROM users WHERE id=?', (uid,)) == 1)
    C.post(s_admin, BASE, '/admin/users/%d/delete' % uid, {'confirm': '1'})
    check('权限', 'admin 二次确认后删除用户允许',
          q1(DB, 'SELECT COUNT(*) FROM users WHERE id=?', (uid,)) == 0)
    C.post(s_admin, BASE, '/admin/users/1/delete')
    check('权限', 'admin 删除自身被拒', q1(DB, 'SELECT COUNT(*) FROM users WHERE id=1') == 1)
    C.post(s_admin, BASE, '/projects/%d/delete' % pid_d)
    conn = sqlite3.connect(DB)
    pcols = [r[1] for r in conn.execute('PRAGMA table_info(projects)')]
    conn.close()
    visible = 'QA-待管理员删除项目' in s_admin.get(BASE + '/projects').text
    check('权限', 'admin 删除项目改为软删除（列表不可见、数据保留）',
          q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (pid_d,)) == 1
          and ('deleted_at' in pcols) and not visible,
          '物理删除或仍在列表')
    return pid_a, pid_c, ct1


def _upload_security(s_admin):
    cc0 = q1(DB, 'SELECT COUNT(*) FROM contract_files')
    with open(SAMPLE_TXT, 'rb') as f:
        r_exe = C.post(s_admin, BASE, '/contracts/upload', files={'file': ('evil.exe', f, 'application/octet-stream')})
    check('上传', '拒绝 .exe 扩展名', r_exe.status_code == 302 and q1(DB, 'SELECT COUNT(*) FROM contract_files') == cc0)
    with open(SAMPLE_TXT, 'rb') as f:
        r_tr = C.post(s_admin, BASE, '/contracts/upload', files={'file': ('../../qa_evil.txt', f, 'text/plain')})
    loc = r_tr.headers.get('Location', '')
    ok = r_tr.status_code == 302 and '/confirm' in loc
    check('上传', '路径穿越文件名不可利用', ok, 'loc=%s' % loc)
    if ok:
        cid = int(loc.rstrip('/').split('/')[-2])
        sp = q1(DB, 'SELECT stored_path FROM contract_files WHERE id=?', (cid,))
        check('上传', '落盘名为 id.ext（不含原始文件名）', bool(re.fullmatch(r'uploads[\\/]\d+\.txt', sp or '')), sp)

    # 伪造 PDF
    r_fake = C.post(s_admin, BASE, '/contracts/upload', files={'file': ('fake.pdf', b'not a pdf', 'application/pdf')})
    latest = q(DB, 'SELECT id,status,error_msg FROM contract_files ORDER BY id DESC LIMIT 1')[0]
    check('上传', '伪造 PDF 安全失败（302+failed，不 500）',
          r_fake.status_code == 302 and latest[1] == 'failed' and bool(latest[2]), latest)
    orphan_ok = True
    try:
        stored = q1(DB, 'SELECT stored_path FROM contract_files WHERE id=?', (latest[0],))
        orphan_path = os.path.join(UPLOAD_DIR, os.path.basename(stored.replace('\\', '/')))
        orphan_ok = not os.path.exists(orphan_path)
    except Exception:
        pass
    check('上传', '上传失败后不残留孤立文件', orphan_ok, '失败记录仍保留文件')

    # 存储型 XSS（合同原文）
    xss_text = "<script>alert('qa-xss')</script>\n合同总金额人民币壹拾陆万伍仟元整（￥165,000.00）\n税率：13%\n"
    r_xss = C.post(s_admin, BASE, '/contracts/upload', files={'file': ('xss.txt', xss_text.encode('utf-8'), 'text/plain')})
    loc = r_xss.headers.get('Location', '')
    if '/confirm' in loc:
        xid = int(loc.rstrip('/').split('/')[-2])
        page = s_admin.get(BASE + '/contracts/%d/raw' % xid).text
        check('上传', '合同原文对脚本转义', '&lt;script&gt;' in page and "<script>alert('qa-xss')" not in page)
    # 项目名 XSS
    _, pid_x = create_project(s_admin, 'QA-XSS', "<script>alert('qa-name')</script>项目", [('科目', '100', '0')])
    page = s_admin.get(BASE + '/projects/%d' % pid_x).text
    check('上传', '项目名称对脚本转义', '&lt;script&gt;' in page and "<script>alert('qa-name')" not in page)

    # 上传大小：用 21MB 必超限文件验证 413（避免 17MB 进入文本解析造成长耗时）
    big = b'A' * (21 * 1024 * 1024)
    r_big = C.post(s_admin, BASE, '/contracts/upload', files={'file': ('big.txt', big, 'text/plain')})
    check('上传', '超过上限的文件应返回 413',
          r_big.status_code == 413, 'code=%s' % r_big.status_code)
    r_after = s_admin.get(BASE + '/projects')
    check('上传', '超限请求后服务仍可用', r_after.status_code == 200)
    check('上传', '服务端上传上限与 README 标注一致（20MB）',
          APP.config.get('MAX_CONTENT_LENGTH') == 20 * 1024 * 1024,
          '实际 %s' % APP.config.get('MAX_CONTENT_LENGTH'))

    # 图片 OCR（默认启用：本机 WinRT 访问问题已修复；无 OCR 的机器可显式 QA_ENABLE_OCR=0 跳过）
    if os.environ.get('QA_ENABLE_OCR', '1') == '0':
        check('上传', '图片合同 OCR（QA_ENABLE_OCR=0，本机无 OCR 环境跳过）', True,
              '如需强制测试请去掉 QA_ENABLE_OCR=0')
    else:
        try:
            from PIL import Image, ImageDraw, ImageFont
        except ImportError:
            ImageFont = None
        if ImageFont is None:
            check('上传', '图片合同 OCR 用例（Pillow 未安装跳过）', True)
        else:
            # 用小字号默认字体 OCR 识别率低，这里用系统中文字体 48px 生成清晰图片
            font = None
            for fp in (r'C:\Windows\Fonts\simhei.ttf', r'C:\Windows\Fonts\msyh.ttc',
                       r'C:\Windows\Fonts\simsun.ttc'):
                if os.path.exists(fp):
                    try:
                        font = ImageFont.truetype(fp, 48)
                        break
                    except OSError:
                        pass
            png = os.path.join(tempfile.gettempdir(), 'qa_ocr_probe.png')
            im = Image.new('RGB', (1400, 500), 'white')
            draw = ImageDraw.Draw(im)
            lines = [('合同总金额：165000.00 元', (40, 40)), ('税率：13%', (40, 140)),
                     ('合同名称：QA OCR 测试合同', (40, 240))]
            for text, xy in lines:
                if font:
                    draw.text(xy, text, font=font, fill='black')
                else:
                    draw.text(xy, text, fill='black')
            im.save(png)
            with open(png, 'rb') as fh:
                r_img = C.post(s_admin, BASE, '/contracts/upload', files={'file': ('ocr_probe.png', fh, 'image/png')})
            img_row = q(DB, 'SELECT status,error_msg FROM contract_files ORDER BY id DESC LIMIT 1')[0]
            check('上传', '图片合同 OCR 可识别并进入确认页',
                  r_img.status_code == 302 and '/confirm' in r_img.headers.get('Location', ''),
                  'status=%s error=%s font=%s' % (img_row[0], img_row[1], bool(font)))


def _state_and_money(s_admin, pid_a, pid_c):
    # CR-04 三本账：付款不再以申请/开票为前置（任意顺序、可多次累计）
    nid = node_ids(pid_c, 'first')[0]
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'pay', 'paid_amount': '100'})
    paid0 = float(q1(DB, 'SELECT paid_amount FROM payment_nodes WHERE id=?', (nid,)) or 0)
    st = q1(DB, 'SELECT status FROM payment_nodes WHERE id=?', (nid,))
    check('状态', '先付款后补申请/开票应被接受（三维并列）',
          abs(paid0 - 100) < 0.005 and st == '部分付款', 'paid=%.2f status=%s' % (paid0, st))
    # 重复付款
    nid = node_ids(pid_c, 'progress')[0]
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'apply', 'apply_amount': '5200'})
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'invoice', 'invoice_amount': '5200', 'invoice_no': 'FP-QA-1'})
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'pay', 'paid_amount': '5200'})
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'pay', 'paid_amount': '5200'})
    paid = float(q1(DB, 'SELECT paid_amount FROM payment_nodes WHERE id=?', (nid,)) or 0)
    due = float(q1(DB, 'SELECT due_amount FROM payment_nodes WHERE id=?', (nid,)) or 0)
    check('状态', '累计付款不得超过应付', paid <= due, '已付 %.2f / 应付 %.2f' % (paid, due))
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'apply', 'apply_amount': '1'})
    st = q1(DB, 'SELECT status FROM payment_nodes WHERE id=?', (nid,))
    check('状态', '已付款节点不应回退为已申请', st != '未开票已申请', 'status=%s' % st)
    # 项目状态回退 + 归档后改账
    C.post(s_admin, BASE, '/projects/%d/status' % pid_c, {'status': '已归档'})
    C.post(s_admin, BASE, '/projects/%d/status' % pid_c, {'status': '进行中'})
    check('状态', '项目状态不应从已归档回退进行中',
          q1(DB, 'SELECT status FROM projects WHERE id=?', (pid_c,)) == '已归档')
    C.post(s_admin, BASE, '/projects/%d/status' % pid_c, {'status': '已归档'})
    nid2 = node_ids(pid_c, 'acceptance')[0]
    C.post(s_admin, BASE, '/nodes/%d/update' % nid2, {'action': 'apply', 'apply_amount': '10'})
    check('状态', '已归档项目应只读', q1(DB, 'SELECT status FROM payment_nodes WHERE id=?', (nid2,)) != '未开票已申请')
    C.post(s_admin, BASE, '/projects/%d/status' % pid_c, {'status': '进行中'})
    # 非法状态
    C.post(s_admin, BASE, '/projects/%d/edit' % pid_a, {'name': 'QA权限-经办项目', 'status': '<b>非法状态</b>'})
    check('状态', '编辑项目应拒绝白名单外状态值',
          q1(DB, 'SELECT status FROM projects WHERE id=?', (pid_a,)) != '<b>非法状态</b>')
    C.post(s_admin, BASE, '/projects/%d/edit' % pid_a, {'name': 'QA权限-经办项目', 'status': '进行中', 'remark': ''})
    # 清空日期残留
    C.post(s_admin, BASE, '/projects/%d/trial' % pid_a, {'trial_date': '2026-01-15'})
    C.post(s_admin, BASE, '/projects/%d/acceptance' % pid_a, {'acceptance_date': '2026-03-10'})
    C.post(s_admin, BASE, '/projects/%d/edit' % pid_a, {'name': 'QA权限-经办项目', 'status': '进行中', 'remark': '',
                                                        'trial_date': '', 'acceptance_date': ''})
    trig = q1(DB, "SELECT trigger_date FROM payment_nodes WHERE project_id=? AND node_type='progress' LIMIT 1", (pid_a,))
    warr = q1(DB, 'SELECT warranty_due_date FROM projects WHERE id=?', (pid_a,))
    check('状态', '清空试运行日期应同步清空进度款触发日期',
          trig is None, 'trigger_date=%s' % trig)
    check('状态', '清空验收日期应同步清空质保到期日',
          warr is None, 'warranty_due_date=%s' % warr)


def _data_accuracy(s_admin):
    seed = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('PJ-2025-DSJ',))
    checks = [('first', 49500.0), ('progress', 85800.0), ('acceptance', 24750.0), ('warranty', 4950.0)]
    for nt, expect in checks:
        actual = float(q1(DB, 'SELECT SUM(due_amount) FROM payment_nodes WHERE project_id=? AND node_type=?', (seed, nt)) or 0)
        check('数据', '种子 %s 合计 %.2f' % (nt, expect), abs(actual - expect) < 0.005, actual)
    total = float(q1(DB, 'SELECT SUM(due_amount) FROM payment_nodes WHERE project_id=?', (seed,)) or 0)
    check('数据', '种子节点合计 165,000.00', abs(total - 165000) < 0.005, total)
    check('数据', '种子试运行日期 2025-11-04', str(q1(DB, 'SELECT trial_date FROM projects WHERE id=?', (seed,))) == '2025-11-04')
    # P2-04 口径（Chief 定）：种子项目仅演示数据，上线初始化不建种子（--no-seed 为生产默认），
    # 故「已付但状态=已申请」不再是缺陷，也不计数；此处仅登记范围外说明，不计 FAIL/XFAIL。
    seed_prog = q(DB, "SELECT paid_amount,status FROM payment_nodes WHERE project_id=? AND node_type='progress'", (seed,))
    check('数据', '[不在上线范围] 种子演示项目进度款状态口径（仅演示数据，生产不初始化种子）', True,
          'seed_prog=%s' % (seed_prog,))

    # 增补口径（CR-04：新建项目无增补，增补走合同变更；4 节点按新总额重算，首付也纳入）
    _, pid_add = create_project(s_admin, 'QA-ADD', 'QA增补口径', [('增补科目', '100000', '0')])
    iid_add = item_ids(pid_add)[0]
    r1, r2 = contract_change(s_admin, pid_add, {iid_add: '120000'})
    nsum = {nt: float(q1(DB, 'SELECT SUM(due_amount) FROM payment_nodes WHERE project_id=? AND node_type=?', (pid_add, nt)) or 0)
            for nt in ('first', 'progress', 'acceptance', 'warranty')}
    add_total = d2(q1(DB, 'SELECT SUM(original_amount+additional_amount) FROM project_items WHERE project_id=?', (pid_add,)))
    check('数据', '合同变更增补：两段式提交应保存新总额 120,000',
          add_total == d2('120000'), '总额=%s r1=%s r2=%s' % (add_total, r1.status_code, getattr(r2, 'status_code', None)))
    check('数据', '增补项目首付按新总额 36,000（含增补）',
          abs(nsum['first'] - 36000) < 0.005, nsum)
    check('数据', '增补项目进度款按总额 62,400', abs(nsum['progress'] - 62400) < 0.005, nsum)
    check('数据', '增补项目验收款 18,000 / 质保金 3,600',
          abs(nsum['acceptance'] - 18000) < 0.005 and abs(nsum['warranty'] - 3600) < 0.005, nsum)
    check('数据', '增补项目节点合计应等于合同总额 120,000',
          abs(sum(nsum.values()) - 120000) < 0.005, '节点合计=%.2f' % sum(nsum.values()))

    # 舍入（会计 HALF_UP，尾差按 质保金→验收→进度→首付 归集；CR-04 新建无增补）
    items = [('甲', '100.05', '0'), ('乙', '400.00', '0'), ('丙', '0.05', '0'), ('丁', '123457.00', '0')]
    _, pid_r = create_project(s_admin, 'QA-ROUND', 'QA舍入', items)
    mismatch = []
    for idx, it in enumerate(items):
        base = d2(it[1])
        expect = {nt: d2(base * C.RATIOS[nt]) for nt in ('first', 'progress', 'acceptance', 'warranty')}
        tail = base - sum(expect.values())
        if tail != 0:
            for nt in ('warranty', 'acceptance', 'progress', 'first'):
                if expect[nt] > 0 and expect[nt] + tail >= 0:
                    expect[nt] += tail
                    break
        item_id = q1(DB, 'SELECT id FROM project_items WHERE project_id=? ORDER BY id LIMIT 1 OFFSET ?', (pid_r, idx))
        for nt in ('first', 'progress', 'acceptance', 'warranty'):
            actual = d2(q1(DB, 'SELECT due_amount FROM payment_nodes WHERE project_id=? AND item_id=? AND node_type=?', (pid_r, item_id, nt)))
            if expect[nt] != actual:
                mismatch.append('%s-%s 期望%s 实际%s' % (it[0], nt, expect[nt], actual))
    check('数据', '项目新建节点金额应按会计四舍五入（HALF_UP，首付按总额、尾差归集）',
          not mismatch, '不匹配 %d 项: %s' % (len(mismatch), mismatch[:4]))
    # 负数金额
    r_neg, pid_neg = create_project(s_admin, 'QA-NEGAMT', 'QA负金额', [('负金额科目', '-1000', '0')])
    neg_due = q1(DB, "SELECT due_amount FROM payment_nodes WHERE project_id=? AND node_type='first'", (pid_neg,)) if pid_neg else None
    check('数据', '项目新建应拒绝负数原金额', pid_neg is None or float(neg_due or 0) >= 0,
          '生成负数应付=%s' % neg_due)
    # 质保期按自然月可配置（CR-05 需求②：不写死 36 个月、不按 1095 天）
    _, pid_w = create_project(s_admin, 'QA-WARRANTY', 'QA质保日期', [('科目', '1000', '0')],
                              warranty_months=36)
    C.post(s_admin, BASE, '/projects/%d/acceptance' % pid_w, {'acceptance_date': '2024-02-29'})
    w = str(q1(DB, 'SELECT warranty_due_date FROM projects WHERE id=?', (pid_w,)))
    check('数据', '质保到期=验收+36 自然月并钳制月末（2024-02-29→2027-02-28）',
          w == '2027-02-28', w)
    C.post(s_admin, BASE, '/projects/%d/acceptance' % pid_w, {'acceptance_date': '2026-03-10'})
    w = str(q1(DB, 'SELECT warranty_due_date FROM projects WHERE id=?', (pid_w,)))
    check('数据', '质保到期按自然月而非固定天数（2026-03-10→2029-03-10）',
          w == '2029-03-10', w)
    _, pid_w12 = create_project(s_admin, 'QA-WARRANTY12', 'QA质保12月', [('科目', '1000', '0')],
                                warranty_months=12)
    C.post(s_admin, BASE, '/projects/%d/acceptance' % pid_w12, {'acceptance_date': '2026-03-10'})
    w = str(q1(DB, 'SELECT warranty_due_date FROM projects WHERE id=?', (pid_w12,)))
    check('数据', '质保期可配置（12 个月：2026-03-10→2027-03-10）', w == '2027-03-10', w)
    _, pid_wnone = create_project(s_admin, 'QA-WARRANTYNONE', 'QA未填质保', [('科目', '1000', '0')])
    C.post(s_admin, BASE, '/projects/%d/acceptance' % pid_wnone, {'acceptance_date': '2026-03-10'})
    w = q1(DB, 'SELECT warranty_due_date FROM projects WHERE id=?', (pid_wnone,))
    wd = q1(DB, "SELECT due_date FROM payment_nodes WHERE project_id=? AND node_type='warranty'",
            (pid_wnone,))
    check('数据', '未填质保期不推算、不套默认 36 个月（到期日与质保金日期均为空）',
          w is None and wd is None, '项目到期=%s 质保金due=%s' % (w, wd))


def _contracts(s_admin, ct1):
    # 确认页基础识别
    page = s_admin.get(BASE + '/contracts/%d/confirm' % ct1).text
    check('合同', '确认页展示识别金额/税率/出处', '165,000.00' in page and '13%' in page and '合同总金额' in page)
    # 比例合计 98%
    _, ct_ratio = upload(s_admin, SAMPLE_TXT, '比例98.txt')
    r = confirm_ct(s_admin, ct_ratio, {'project_no': 'QA-RATIO', 'contract_name': '比例98%项目',
                                       'original_amount': '165000', 'additional_amount': '0', 'tax_rate': '13%',
                                       'ratio_first': '30', 'ratio_progress': '50', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
    check('合同', '比例合计 98% 应被拒绝', r.status_code != 302 or q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-RATIO',)) is None,
          '仍生成项目')
    # 负比例
    _, ct_neg = upload(s_admin, SAMPLE_TXT, '负比例.txt')
    r = confirm_ct(s_admin, ct_neg, {'project_no': 'QA-NEG', 'contract_name': '负比例项目',
                                     'original_amount': '165000', 'additional_amount': '0', 'tax_rate': '13%',
                                     'ratio_first': '-10', 'ratio_progress': '52', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
    neg_pid = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-NEG',))
    neg_due = q1(DB, "SELECT due_amount FROM payment_nodes WHERE project_id=? AND node_type='first'", (neg_pid,)) if neg_pid else None
    check('合同', '负比例应被拒绝', neg_pid is None or float(neg_due or 0) >= 0,
          '生成负数应付=%s' % neg_due)
    # 增补：确认页不再有增补输入（CR-04），增补只能走合同变更
    _, ct_add = upload(s_admin, SAMPLE_TXT, '增补合同.txt')
    confirm_ct(s_admin, ct_add, {'project_no': 'QA-CT-ADD', 'contract_name': '合同增补项目',
                                 'original_amount': '100000', 'additional_amount': '20000', 'tax_rate': '13%',
                                 'ratio_first': '30', 'ratio_progress': '52', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
    pid_add = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-CT-ADD',))
    if pid_add:
        add_total = d2(q1(DB, 'SELECT SUM(original_amount+additional_amount) FROM project_items WHERE project_id=?', (pid_add,)))
        nsum = {nt: float(q1(DB, 'SELECT SUM(due_amount) FROM payment_nodes WHERE project_id=? AND node_type=?', (pid_add, nt)) or 0)
                for nt in ('first', 'progress', 'acceptance', 'warranty')}
        check('合同', '确认页忽略增补输入：首次确认只落合同原金额 100,000',
              add_total == d2('100000') and abs(sum(nsum.values()) - 100000) < 0.005,
              '总额=%s 节点合计=%.2f' % (add_total, sum(nsum.values())))
        r1, r2 = contract_change(s_admin, pid_add, {item_ids(pid_add)[0]: '120000'})
        nsum = {nt: float(q1(DB, 'SELECT SUM(due_amount) FROM payment_nodes WHERE project_id=? AND node_type=?', (pid_add, nt)) or 0)
                for nt in ('first', 'progress', 'acceptance', 'warranty')}
        check('合同', '合同变更增补：4 节点按新总额（首付 36000 / 进度 62400 / 合计 120000）',
              abs(nsum['first'] - 36000) < 0.005 and abs(nsum['progress'] - 62400) < 0.005
              and abs(sum(nsum.values()) - 120000) < 0.005, nsum)
    # 合同确认路径的舍入（P1-07 另一条链路）
    _, ct_round = upload(s_admin, SAMPLE_TXT, '舍入合同.txt')
    confirm_ct(s_admin, ct_round, {'project_no': 'QA-CT-ROUND', 'contract_name': '舍入合同',
                                   'original_amount': '100.05', 'additional_amount': '0', 'tax_rate': '13%',
                                   'ratio_first': '30', 'ratio_progress': '52', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
    ct_round_pid = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-CT-ROUND',))
    if ct_round_pid:
        first_due = float(q1(DB, "SELECT due_amount FROM payment_nodes WHERE project_id=? AND node_type='first'", (ct_round_pid,)) or 0)
        check('合同', '合同确认路径也应按 HALF_UP 舍入（100.05×30%=30.02）',
              abs(first_due - 30.02) < 0.005, '首付=%.2f' % first_due)
    # 首次确认生成项目，再次提交应更新原项目而不新建
    # 注意：比例合计必须为 100%（新校验），故用 25/57/15/3 而不是 25/52/15/3
    cnt0 = q1(DB, 'SELECT COUNT(*) FROM projects')
    confirm_ct(s_admin, ct1, {'project_no': 'QA-CT1', 'contract_name': '首次确认项目',
                              'original_amount': '165000', 'additional_amount': '0', 'tax_rate': '13%',
                              'ratio_first': '25', 'ratio_progress': '57', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
    ct1_pid = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-CT1',))
    check('合同', '首次确认生成项目与节点', ct1_pid is not None)
    cnt1 = q1(DB, 'SELECT COUNT(*) FROM projects')
    # 回改比例属金额变更 → 必须先返回差异确认页，带 confirm_token 二次提交才生效
    r_diff = confirm_ct(s_admin, ct1, {'contract_name': '二次确认项目', 'original_amount': '165000',
                                       'additional_amount': '0', 'tax_rate': '13%',
                                       'ratio_first': '30', 'ratio_progress': '52',
                                       'ratio_acceptance': '15', 'ratio_warranty': '3'})
    m_token = re.search(r'name="confirm_token" value="([^"]+)"', r_diff.text)
    check('合同', '回改金额需二次确认（返回差异确认页）', r_diff.status_code == 200 and m_token is not None,
          'code=%s token=%s' % (r_diff.status_code, bool(m_token)))
    if m_token:
        confirm_ct(s_admin, ct1, {'contract_name': '二次确认项目', 'original_amount': '165000',
                                  'additional_amount': '0', 'tax_rate': '13%',
                                  'ratio_first': '30', 'ratio_progress': '52',
                                  'ratio_acceptance': '15', 'ratio_warranty': '3',
                                  'confirm_token': m_token.group(1)})
    check('合同', '重复确认不应新建项目', q1(DB, 'SELECT COUNT(*) FROM projects') == cnt1, 'cnt0=%s cnt1=%s' % (cnt0, cnt1))
    if ct1_pid:
        first_due = float(q1(DB, "SELECT due_amount FROM payment_nodes WHERE project_id=? AND node_type='first'", (ct1_pid,)) or 0)
        check('合同', '无付款记录时回改比例可更新原项目节点', abs(first_due - 49500) < 0.005, '首付=%.2f' % first_due)
    # 已付款后回改金额 → 500
    _, ct_pay = upload(s_admin, SAMPLE_TXT, '回改金额.txt')
    confirm_ct(s_admin, ct_pay, {'project_no': 'QA-RECONF', 'contract_name': '回改金额项目',
                                 'original_amount': '165000', 'additional_amount': '0', 'tax_rate': '13%',
                                 'ratio_first': '30', 'ratio_progress': '52', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
    rp = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-RECONF',))
    if rp:
        pf = node_ids(rp, 'first')[0]
        for data in ({'action': 'apply', 'apply_amount': '49500'},
                     {'action': 'invoice', 'invoice_amount': '49500', 'invoice_no': 'FP-RECONF'},
                     {'action': 'pay', 'paid_amount': '49500', 'pay_date': '2026-10-20'}):
            C.post(s_admin, BASE, '/nodes/%d/update' % pf, data)
        r = confirm_ct(s_admin, ct_pay, {'contract_name': '回改金额项目（改小）', 'original_amount': '100000',
                                         'additional_amount': '0', 'tax_rate': '13%',
                                         'ratio_first': '30', 'ratio_progress': '52', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
        check('合同', '有付款记录时回改金额应安全处理（非 500）',
              r.status_code != 500, 'code=%s' % r.status_code)
        check('合同', '回改失败时不得丢失付款记录',
              q1(DB, 'SELECT COUNT(*) FROM payment_records WHERE node_id=?', (pf,)) == 1)


def _concurrency(s_admin):
    # 8 并发申请 × 40 轮（CR04-01 验收强度对齐开发口径）：
    # 全部成功、无 500、单号全局唯一、累计申请=成功笔数
    _, pid = create_project(s_admin, 'QA-CONC-APPLY', 'QA并发申请', [('科目', '10000', '0')])
    nid = node_ids(pid, 'first')[0]
    codes = []
    for _round in range(40):
        res = run_threads(8, lambda s, i, n=nid: C.post(
            s, BASE, '/nodes/%d/update' % n, {'action': 'apply', 'apply_amount': '1'}))
        codes.extend(getattr(x, 'status_code', 'EXC') for x in res)
    applied = float(q1(DB, 'SELECT applied_amount FROM payment_nodes WHERE id=?', (nid,)) or 0)
    apps = q1(DB, 'SELECT COUNT(*) FROM payment_applications WHERE node_id=?', (nid,))
    uniq = q1(DB, 'SELECT COUNT(DISTINCT apply_no) FROM payment_applications WHERE node_id=?', (nid,))
    dist = {}
    for c in codes:
        dist[c] = dist.get(c, 0) + 1
    check('并发', '8 并发申请 × 40 轮全部成功、无 500',
          len(codes) == 320 and all(c == 302 for c in codes), '状态分布=%s' % dist)
    check('并发', '并发申请单号全局唯一且累计申请=成功笔数（CR04-01）',
          apps == 320 and uniq == 320 and abs(applied - 320) < 0.005,
          '申请单=%s 唯一单号=%s 累计申请=%s' % (apps, uniq, applied))

    # 自动单号生成器已退化为历史工具（CR-05 起单号人工必填）：断言格式与可控后缀，
    # 不再做概率性「5000 次必须全唯一」断言（32^6 空间下约 1% 概率误报，属测试脆弱）。
    import re as _re
    from app.routes import make_apply_no
    sample = [make_apply_no() for _ in range(50)]
    check('并发', '历史自动单号格式 AP+14位时间-6位随机（无易混淆字符）',
          all(_re.match(r'^AP\d{14}-[A-Z2-9]{6}$', s) for s in sample),
          '样例=%s' % (sample[:2],))
    check('并发', '自动单号支持指定后缀（便于工具/旧数据复用）',
          make_apply_no('TEST01').endswith('-TEST01'), 'no=%s' % (make_apply_no('TEST01'),))

    # 并发付款：节点已付金额必须等于付款流水合计（不丢更新）
    lost = []
    for trial in range(3):
        _, p = create_project(s_admin, 'QA-LU-%d' % trial, 'QA并发付款%d' % trial, [('科目', '10000', '0')])
        n = node_ids(p, 'first')[0]
        # 先进入「已申请」：状态机不允许未申请直接付款
        C.post(s_admin, BASE, '/nodes/%d/update' % n,
               {'action': 'apply', 'apply_amount': '2000', 'invoice_amount': '2000',
                'invoice_no': 'FP-LU-%d' % trial})
        res = run_threads(2, lambda s, i, n=n: C.post(s, BASE, '/nodes/%d/update' % n,
                                                     {'action': 'pay', 'paid_amount': '1000', 'pay_date': '2026-10-20'}))
        codes = [getattr(x, 'status_code', 'EXC') for x in res]
        paid = float(q1(DB, 'SELECT paid_amount FROM payment_nodes WHERE id=?', (n,)) or 0)
        pay_sum = float(q1(DB, 'SELECT COALESCE(SUM(paid_amount),0) FROM payment_records WHERE node_id=?', (n,)) or 0)
        recs = q1(DB, 'SELECT COUNT(*) FROM payment_records WHERE node_id=?', (n,))
        lost.append((paid, pay_sum, recs, codes))
    check('并发', '两人同时付款后节点已付应与流水合计一致（无丢失更新）',
          all(abs(paid - pay_sum) < 0.005 and 1 <= recs <= 2 and 500 not in codes
              and 'EXC' not in codes for paid, pay_sum, recs, codes in lost),
          '实测 (node_paid, records_sum, records, codes)=%s' % lost)

    # 并发同编号项目
    dup_form = {'project_no': 'QA-DUP', 'name': '重复编号',
                'item_name': ['a'], 'original_amount': ['1']}
    dup_form.update(C.RATIO_FORM)  # CR-07 ②：节点勾选 + 比例
    res = run_threads(2, lambda s, i: C.post(s, BASE, '/projects/new', dict(dup_form)))
    codes = sorted(getattr(x, 'status_code', 'EXC') for x in res)
    check('并发', '并发创建同编号项目不应 500', 500 not in codes, 'codes=%s' % codes)


def _audit_and_config(s_admin, pid_a, ct1):
    tables = [x[0] for x in q(DB, "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    audit_like = [t for t in tables if any(k in t.lower() for k in ('log', 'audit', 'history'))]
    check('审计', '应存在审计/操作日志表', bool(audit_like), tables)
    pnode_cols = [x[1] for x in q(DB, 'PRAGMA table_info(payment_nodes)')]
    check('审计', '付款节点应记录 updated_at/updated_by',
          'updated_at' in pnode_cols or 'updated_by' in pnode_cols, pnode_cols)
    pcols = [x[1] for x in q(DB, 'PRAGMA table_info(projects)')]
    check('审计', '项目应记录 updated_at/updated_by', 'updated_at' in pcols or 'updated_by' in pcols, pcols)
    cfcols = [x[1] for x in q(DB, 'PRAGMA table_info(contract_files)')]
    check('审计', '合同应记录确认人/确认时间',
          'confirmed_by' in cfcols or 'confirmed_at' in cfcols, cfcols)
    check('审计', '删除项目应可追溯（审计日志/软删标记）',
          bool(audit_like) or ('deleted_at' in pcols) or ('is_deleted' in pcols), '物理删除无痕')
    rec_cols = [x[1] for x in q(DB, 'PRAGMA table_info(payment_records)')]
    check('审计', '付款流水保留操作人（部分可追溯）', 'operator_name' in rec_cols)

    # CSRF：用显式开启校验的测试客户端（实时服务为测试模式，默认不强制 CSRF）
    page = s_admin.get(BASE + '/projects/%d' % pid_a).text
    check('安全', '表单应包含 CSRF token', 'csrf' in page.lower(), '页面无 token')
    csrf_client = _make_csrf_client()
    _csrf_login(csrf_client)
    r = csrf_client.post('/projects/%d/items' % pid_a,
                         data={'item_name': 'csrf测试科目', 'original_amount': '1'})
    check('安全', '无 CSRF token 的表单提交应被拒绝', r.status_code in (400, 403),
          'code=%s（直接成功）' % r.status_code)

    # WAL
    conn = sqlite3.connect(DB)
    jm = conn.execute('PRAGMA journal_mode').fetchone()[0]
    conn.close()
    check('配置', 'SQLite 运行于 WAL 模式', str(jm).lower() == 'wal', jm)
    # 错误页
    r = s_admin.get(BASE + '/projects/999999')
    check('配置', '404 页面应为中文友好页', r.status_code == 404 and ('页面不存在' in r.text or '未找到' in r.text),
          '默认 Not Found 英文页')
    # 依赖：Pillow 缺失 + 版本锁定（架构师在锁依赖）
    req = open(os.path.join(PROJECT_ROOT, 'requirements.txt'), encoding='utf-8').read()
    req_lines = [ln.strip() for ln in req.splitlines() if ln.strip() and not ln.strip().startswith('#')]
    check('配置', 'requirements.txt 应声明 Pillow（扫描件脚本依赖）',
          any('pillow' in ln.lower() for ln in req_lines), req.replace('\n', '; '))
    check('配置', 'requirements.txt 应锁定版本（==）',
          bool(req_lines) and all('==' in ln for ln in req_lines),
          req.replace('\n', '; '))
    # e2e_scan_pdf.py 失败时应有汇总且退出码非 0
    scan_src = open(os.path.join(PROJECT_ROOT, 'scripts', 'e2e_scan_pdf.py'), encoding='utf-8').read()
    has_counter = ('FAIL' in scan_src and 'PASS' in scan_src)
    has_exit = ('sys.exit(1)' in scan_src or 'exit(1)' in scan_src or 'raise SystemExit' in scan_src)
    check('配置', 'e2e_scan_pdf.py 失败时应有 PASS/FAIL 汇总且退出码非 0',
          has_counter and has_exit, '失败仅 print 后 return，退出码仍为 0')
    # 文件日志
    app_init = open(os.path.join(PROJECT_ROOT, 'app', '__init__.py'), encoding='utf-8').read()
    check('配置', '应用应配置文件日志（FileHandler/轮转）',
          'FileHandler' in app_init or 'RotatingFileHandler' in app_init, '仅 stderr')
    # viewer 打开确认页不应看到可编辑表单
    s_view, _ = C.login(BASE, 'viewer', '123456')
    page = s_view.get(BASE + '/contracts/%d/confirm' % ct1).text
    check('配置', '只读角色不应看到可提交的合同编辑表单',
          'name="ratio_first"' not in page, 'viewer 可见可编辑表单')


def _audit_has_table():
    return bool(q(DB, "SELECT name FROM sqlite_master WHERE type='table' AND name='audit_logs'"))


def _audit_cols():
    return [r[1] for r in q(DB, 'PRAGMA table_info(audit_logs)')] if _audit_has_table() else []


def _audit_max_id():
    if not _audit_has_table():
        return 0
    rows = q(DB, 'SELECT COALESCE(MAX(id),0) FROM audit_logs')
    return int(rows[0][0] or 0) if rows else 0


def _audit_rows(min_id=0):
    if not _audit_has_table():
        return []
    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute('SELECT * FROM audit_logs WHERE id>? ORDER BY id', (min_id,))]
    finally:
        conn.close()


def _empty_json(value):
    return value is None or str(value).strip() in ('', '{}', 'null')


def _audit_trails(s_admin):
    """批次 3（P0-02 审计留痕）验收：登录、业务变更、删除、查询页权限与不可篡改、updated_*。"""
    cols = _audit_cols()
    # 兼容计划字段名（occurred_at/entity_type/entity_id/user_agent）与实际实现（ts/object_type/object_id/ua）
    field_ok = (
        any(c in cols for c in ('occurred_at', 'ts'))
        and 'actor_id' in cols and 'actor_name' in cols and 'action' in cols
        and any(c in cols for c in ('entity_type', 'object_type'))
        and any(c in cols for c in ('entity_id', 'object_id'))
        and 'before_json' in cols and 'after_json' in cols
    )
    check('审计留痕', 'audit_logs 表存在且含人/动作/对象/前后值字段',
          field_ok, 'audit_logs 列=%s' % cols)

    # 1) 登录成功/失败留痕
    base = _audit_max_id()
    C.login(BASE, 'admin', 'admin123')
    requests.post(BASE + '/login', data={'username': 'admin', 'password': 'bad'})
    rows = [r for r in _audit_rows(base)
            if 'login' in (str(r.get('action', '')) + str(r.get('entity_type', ''))).lower()]
    check('审计留痕', '登录成功与失败均写审计', len(rows) >= 2,
          '新增 login 审计行=%d' % len(rows))
    if rows:
        text = ' '.join(str(r.get('action', '')) + ' ' + str(r.get('result', '')) + ' '
                        + str(r.get('after_json', '')) for r in rows).lower()
        check('审计留痕', '审计可区分登录成功/失败',
              any(k in text for k in ('fail', '失败', 'denied'))
              and any(k in text for k in ('success', '成功', 'ok')),
              text[:200])

    # 2) 节点申请→开票→付款留痕
    s, _ = C.login(BASE, 'admin', 'admin123')
    _, pid = create_project(s, 'QA-AUDIT', 'QA审计节点', [('审计科目', '10000', '0')])
    nid = node_ids(pid, 'first')[0]
    base = _audit_max_id()
    C.post(s, BASE, '/nodes/%d/update' % nid, {'action': 'apply', 'apply_amount': '3000'})
    C.post(s, BASE, '/nodes/%d/update' % nid, {'action': 'invoice', 'invoice_amount': '3000', 'invoice_no': 'FP-AUDIT'})
    C.post(s, BASE, '/nodes/%d/update' % nid, {'action': 'pay', 'paid_amount': '3000', 'pay_date': '2026-10-23'})
    rows = _audit_rows(base)
    node_rows = [r for r in rows
                 if str(r.get('entity_id') or r.get('object_id')) == str(nid)
                 or str(r.get('project_id')) == str(pid)]
    check('审计留痕', '节点申请/开票/付款均留痕（≥3 条）', len(node_rows) >= 3,
          '节点相关审计=%d' % len(node_rows))
    check('审计留痕', '节点审计含操作人、对象、before/after',
          bool(node_rows)
          and all(str(r.get('actor_name') or '').strip() for r in node_rows)
          and all(any(str(r.get(k) or '').strip() for k in ('entity_type', 'object_type', 'entity_id', 'object_id', 'project_id')) for r in node_rows)
          and sum(1 for r in node_rows if not _empty_json(r.get('before_json')) or not _empty_json(r.get('after_json'))) >= 2,
          '示例=%s' % (node_rows[:1] if node_rows else '无'))

    # 3) 项目编辑 / 状态变更留痕
    base = _audit_max_id()
    C.post(s, BASE, '/projects/%d/edit' % pid, {'name': 'QA审计节点-改名', 'remark': '审计备注', 'status': '进行中'})
    C.post(s, BASE, '/projects/%d/status' % pid, {'status': '已归档'})
    rows = _audit_rows(base)
    proj_rows = [r for r in rows
                 if str(r.get('project_id')) == str(pid)
                 or str(r.get('entity_id') or r.get('object_id')) == str(pid)]
    check('审计留痕', '项目编辑与状态变更均留痕（≥2 条）', len(proj_rows) >= 2,
          '项目相关审计=%d' % len(proj_rows))
    check('审计留痕', '项目编辑/状态审计含 before/after 明细',
          any(not _empty_json(r.get('before_json')) and not _empty_json(r.get('after_json')) for r in proj_rows),
          '项目相关审计=%s' % proj_rows[:1])

    # 4) 删除留痕（允许先只做到「有日志」，软删另算）
    _, pid_del = create_project(s, 'QA-AUDIT-DEL', 'QA审计删除', [('科目', '1000', '0')])
    base = _audit_max_id()
    C.post(s, BASE, '/projects/%d/delete' % pid_del)
    rows = _audit_rows(base)
    del_rows = [r for r in rows
                if 'delete' in str(r.get('action', '')).lower() or '删除' in str(r.get('action', ''))
                or 'delete' in str(r.get('entity_type') or r.get('object_type') or '').lower()]
    check('审计留痕', '项目删除留痕（仅日志即可，软删另算）', bool(del_rows),
          '删除审计行=%d' % len(del_rows))

    # 5) 审计查询页：admin 可访问、viewer/operator 被拒、不可篡改
    candidates = ['/admin/audit', '/admin/audit-logs', '/audit', '/audit-logs', '/admin/logs']
    found = None
    for path in candidates:
        r = s.get(BASE + path, allow_redirects=False)
        if r.status_code == 200:
            found = (path, r.text)
            break
    check('审计留痕', '管理员可访问审计查询页', found is not None,
          '候选路径均不可用：%s' % candidates)
    if found:
        path, page = found
        check('审计留痕', '审计页可展示操作记录', '审计' in page or '删除' in page or 'login' in page.lower(),
              '页面已返回')
        sv, _ = C.login(BASE, 'viewer', '123456')
        so, _ = C.login(BASE, 'jbr', '123456')
        check('审计留痕', 'viewer 访问审计页被拒',
              sv.get(BASE + path, allow_redirects=False).status_code in (302, 403),
              'viewer 可访问 %s' % path)
        check('审计留痕', 'operator 访问审计页被拒',
              so.get(BASE + path, allow_redirects=False).status_code in (302, 403),
              'operator 可访问 %s' % path)
        rp = s.post(BASE + path, data={}, allow_redirects=False)
        check('审计留痕', '审计页不接受 POST（不可经 UI 修改/删除）',
              rp.status_code in (404, 403, 405), 'POST code=%s' % rp.status_code)
        check('审计留痕', '审计页无 POST/删除表单',
              re.search(r'<form[^>]*action="[^"]*audit[^"]*"[^>]*method=["\']?post', page, re.I) is None
              and '删除审计' not in page and '清空日志' not in page,
              '页面含 POST 表单或删除入口')

    # 6) updated_at / updated_by：字段存在且变更后更新
    ncols = [r[1] for r in q(DB, 'PRAGMA table_info(payment_nodes)')]
    pcols = [r[1] for r in q(DB, 'PRAGMA table_info(projects)')]
    if 'updated_at' in ncols and 'updated_by' in ncols:
        _, p_ts = create_project(s, 'QA-AUDIT-TS', 'QA审计时间戳', [('科目', '1000', '0')])
        n_ts = node_ids(p_ts, 'first')[0]
        before = q(DB, 'SELECT updated_at, updated_by FROM payment_nodes WHERE id=?', (n_ts,))[0]
        C.post(s, BASE, '/nodes/%d/update' % n_ts, {'action': 'apply', 'apply_amount': '300'})
        after = q(DB, 'SELECT updated_at, updated_by FROM payment_nodes WHERE id=?', (n_ts,))[0]
        check('审计留痕', '节点变更后 updated_at/updated_by 已更新',
              after[0] is not None and str(after[0]) != str(before[0]) and str(after[1]) == '1',
              'before=%s after=%s' % (before, after))
    else:
        check('审计留痕', '节点变更后 updated_at/updated_by 已更新', False,
              'payment_nodes 缺字段', xfail='P0-02')
    if 'updated_at' in pcols and 'updated_by' in pcols:
        _, pid_ts = create_project(s_admin, 'QA-AUDIT-PTS', 'QA审计项目时间戳', [('科目', '1000', '0')])
        before = q(DB, 'SELECT updated_at, updated_by FROM projects WHERE id=?', (pid_ts,))[0]
        C.post(s_admin, BASE, '/projects/%d/edit' % pid_ts,
               {'name': 'QA审计项目时间戳-改名', 'status': '进行中', 'remark': ''})
        after = q(DB, 'SELECT updated_at, updated_by FROM projects WHERE id=?', (pid_ts,))[0]
        check('审计留痕', '项目编辑后 updated_at/updated_by 已更新',
              after[0] is not None and str(after[0]) != str(before[0]) and str(after[1]) == '1',
              'before=%s after=%s' % (before, after))
    else:
        check('审计留痕', '项目编辑后 updated_at/updated_by 已更新', False,
              'projects 缺字段', xfail='P0-02')


def _make_csrf_client():
    """批次 4a：显式打开 CSRF 校验的测试客户端（与实时服务共用临时库）。"""
    app = C.make_app(DB, CSRF_ENABLED=True, SECRET_KEY=C.DEFAULT_SECRET)
    return app.test_client()


def _csrf_login(client):
    page = client.get('/login').get_data(as_text=True)
    m = re.search(r'name="csrf_token" value="([^"]+)"', page)
    data = {'username': 'admin', 'password': 'admin123'}
    if m:
        data['csrf_token'] = m.group(1)
    return client.post('/login', data=data, follow_redirects=False), m


def _security_baseline(s_admin):
    """批次 4a（安全基线）验收：CSRF、密钥、会话、登出 POST、错误页、越权收口。"""
    # 1) CSRF：无 token 的 POST 应 403 中文页；带 token 可通过
    client = _make_csrf_client()
    _csrf_login(client)
    _, pid_sec = create_project(s_admin, 'QA-SEC', 'QA安全基线', [('科目', '1000', '0')])
    page = client.get('/projects/%d' % pid_sec).get_data(as_text=True)
    m = re.search(r'name="csrf_token" value="([^"]+)"', page)
    r_no = client.post('/projects/%d/delete' % pid_sec, data={})
    body = r_no.get_data(as_text=True)
    has_cn = any('\u4e00' <= ch <= '\u9fff' for ch in body)
    check('安全基线', '无 CSRF token 的 POST 应被拒绝（403 中文页）',
          r_no.status_code == 403 and has_cn,
          'code=%s' % r_no.status_code)
    token = m.group(1) if m else None
    check('安全基线', '页面表单包含 CSRF token 字段', token is not None, '未找到 csrf_token')
    if token:
        r_ok = client.post('/projects/%d/delete' % pid_sec, data={'csrf_token': token})
        check('安全基线', '携带有效 CSRF token 的 POST 可执行',
              r_ok.status_code in (200, 302), 'code=%s' % r_ok.status_code)

    # 2) SECRET_KEY：未配置时不得使用可预测默认值（否则可伪造会话）
    forged = None
    try:
        from flask import Flask
        from flask.sessions import SecureCookieSessionInterface
        _a = Flask('qa-sec')
        _a.secret_key = C.DEFAULT_SECRET
        forged = SecureCookieSessionInterface().get_signing_serializer(_a).dumps({'user_id': 1})
    except Exception:
        pass
    old_env = os.environ.pop('SECRET_KEY', None)
    secret_ok = False
    try:
        try:
            app2 = C.make_app(DB)
            tc2 = app2.test_client()
            if forged:
                tc2.set_cookie('session', forged, domain='localhost')
            secret_ok = tc2.get('/admin/users', allow_redirects=False).status_code != 200
        except Exception:
            secret_ok = True  # 启动失败（fail-fast）也算通过
    finally:
        if old_env is not None:
            os.environ['SECRET_KEY'] = old_env
    check('安全基线', '未配置 SECRET_KEY 时不使用可预测默认值',
          secret_ok, '默认密钥可伪造管理员会话')

    # 3) 登出改 POST；GET 应 405
    s2, _ = C.login(BASE, 'admin', 'admin123')
    r_get = s2.get(BASE + '/logout', allow_redirects=False)
    check('安全基线', '登出仅接受 POST（GET /logout 返回 405）',
          r_get.status_code == 405, 'GET code=%s' % r_get.status_code)
    page = s2.get(BASE + '/projects').text
    check('安全基线', '页面退出入口为 POST 表单',
          re.search(r'<form[^>]*action="/logout"[^>]*method=["\']?post', page, re.I) is not None,
          '仍为 GET 链接')

    # 4) 会话 Cookie：HttpOnly + SameSite=Lax + 8h 过期
    _, r = C.login(BASE, 'admin', 'admin123')
    sc = r.headers.get('Set-Cookie', '')
    check('安全基线', '会话 Cookie 满足 HttpOnly + SameSite=Lax + 8h 过期',
          ('HttpOnly' in sc) and ('SameSite=Lax' in sc.replace(' ', ''))
          and (('Max-Age=28800' in sc) or ('Expires=' in sc)),
          sc)

    # 5) 错误页：404/413 中文；403/404/413/500 均有处理器
    r404 = s_admin.get(BASE + '/projects/999999')
    check('安全基线', '404 页面为中文友好页（含「页面不存在」）',
          r404.status_code == 404 and '页面不存在' in r404.text,
          '默认英文 404 页')
    big = b'A' * (21 * 1024 * 1024)
    r413 = C.post(s_admin, BASE, '/contracts/upload', files={'file': ('sec_big.txt', big, 'text/plain')})
    body413 = r413.text
    check('安全基线', '413 超限页为中文友好提示',
          r413.status_code == 413 and any('\u4e00' <= ch <= '\u9fff' for ch in body413),
          'code=%s body=%s' % (r413.status_code, body413[:80]))
    src = open(os.path.join(PROJECT_ROOT, 'app', '__init__.py'), encoding='utf-8').read()
    src += open(os.path.join(PROJECT_ROOT, 'app', 'routes.py'), encoding='utf-8').read()
    handlers_ok = all(('errorhandler(%d)' % code) in src for code in (403, 404, 413, 500))
    check('安全基线', '403/404/413/500 均注册中文错误处理器', handlers_ok,
          '缺 errorhandler')

    # 6) 越权收口：operator 编辑页不应渲染状态字段
    s_op, _ = C.login(BASE, 'jbr', '123456')
    page = s_op.get(BASE + '/projects/%d/edit' % pid_sec).text
    check('安全基线', '经办人编辑页不渲染项目状态字段',
          'name="status"' not in page, '仍然渲染 name="status"')


def _audit_extras(s_admin):
    """批次 3 补充验收：停用登录、停用/启用审计、筛选分页、审计降级、updated_by 落值。"""
    s_admin, _ = C.login(BASE, 'admin', 'admin123')
    # 1) 停用后登录被拒 + 停用/启用审计
    C.post(s_admin, BASE, '/admin/users/new',
           {'username': 'qa_dis_u', 'display_name': 'QA停用用户', 'password': 'Qa#123456', 'role': 'viewer'})
    uid = q1(DB, 'SELECT id FROM users WHERE username=?', ('qa_dis_u',))
    check('审计补充', '新建用户可登录', C.login(BASE, 'qa_dis_u', 'Qa#123456')[1].status_code == 302)
    if uid is None:
        check('审计补充', '停用后登录被拒', False, '测试用户创建失败', xfail='P1-10')
    else:
        base = _audit_max_id()
        C.post(s_admin, BASE, '/admin/users/%d/toggle' % uid)
        _, r_fail = C.login(BASE, 'qa_dis_u', 'Qa#123456')
        check('审计补充', '停用后登录被拒', r_fail.status_code == 200, 'code=%s' % r_fail.status_code)
        rows = _audit_rows(base)
        acts = [str(r.get('action', '')) for r in rows]
        dis_rows = [r for r in rows if str(r.get('action')) == 'user.disable']
        check('审计补充', '停用操作写审计（user.disable，含 is_active 前后值）',
              bool(dis_rows) and not _empty_json(dis_rows[0].get('before_json'))
              and not _empty_json(dis_rows[0].get('after_json')),
              '动作=%s' % acts)
        base = _audit_max_id()
        C.post(s_admin, BASE, '/admin/users/%d/toggle' % uid)
        check('审计补充', '启用后恢复登录', C.login(BASE, 'qa_dis_u', 'Qa#123456')[1].status_code == 302)
        en_rows = [r for r in _audit_rows(base) if str(r.get('action')) == 'user.enable']
        check('审计补充', '启用操作写审计（user.enable）', bool(en_rows), '动作=%s' % [r.get('action') for r in _audit_rows(base)])

    # 2) 审计筛选 + 分页（脚本注入 60 条合成记录；页面大小 50）
    conn = sqlite3.connect(DB, timeout=15)
    try:
        conn.executemany(
            'INSERT INTO audit_logs (ts, actor_id, actor_name, action, object_type, object_id, '
            'project_id, before_json, after_json, ip, ua, result) '
            "VALUES (?, 1, 'QA', ?, 'synthetic', 0, NULL, '{}', '{}', '127.0.0.1', 'qa', 'ok')",
            [('2099-01-01 00:00:%02d' % i, 'qa.page.%02d' % i) for i in range(60)])
        conn.commit()
    finally:
        conn.close()
    page1 = s_admin.get(BASE + '/admin/audit').text
    page2 = s_admin.get(BASE + '/admin/audit?page=2').text
    filt = s_admin.get(BASE + '/admin/audit?action=qa.page.00').text

    def _tbody(html):
        m = re.search(r'<tbody>(.*?)</tbody>', html, re.S | re.I)
        return m.group(1) if m else ''
    body1, body2, body_f = _tbody(page1), _tbody(page2), _tbody(filt)
    check('审计补充', '审计页分页：第 1 页为最新、第 2 页含更早记录',
          ('qa.page.59' in body1) and ('qa.page.00' not in body1)
          and ('qa.page.00' in body2), 'page1/2 分页异常')
    check('审计补充', '审计页按动作筛选生效',
          ('qa.page.00' in body_f) and ('qa.page.59' not in body_f), '筛选结果异常')
    check('审计补充', '审计页非法页码被钳制（page=999 仍 200）',
          s_admin.get(BASE + '/admin/audit?page=999').status_code == 200)

    # 3) updated_by 记录实际操作人（经办人 id=2）
    s_op, _ = C.login(BASE, 'jbr', '123456')
    _, pid_op = create_project(s_op, 'QA-UPDBY', 'QA操作人留痕', [('科目', '1000', '0')])
    n_op = node_ids(pid_op, 'first')[0]
    C.post(s_op, BASE, '/nodes/%d/update' % n_op, {'action': 'apply', 'apply_amount': '300'})
    upd = q(DB, 'SELECT updated_by FROM payment_nodes WHERE id=?', (n_op,))[0][0]
    check('审计补充', 'updated_by 记录实际操作人（经办人 id=2）', str(upd) == '2', 'updated_by=%s' % upd)

    # 4) 审计表缺失时业务降级（放最后：会删除临时库的 audit_logs）
    conn = sqlite3.connect(DB, timeout=15)
    try:
        conn.execute('DROP TABLE audit_logs')
        conn.commit()
    finally:
        conn.close()
    degrade = {'project_no': 'QA-DEGRADE', 'name': 'QA审计降级', 'item_name': ['科目'], 'original_amount': ['100']}
    degrade.update(C.RATIO_FORM)
    r = C.post(s_admin, BASE, '/projects/new', degrade)
    exists = q1(DB, 'SELECT COUNT(*) FROM projects WHERE project_no=?', ('QA-DEGRADE',))
    check('审计补充', '审计表缺失时业务降级（不 500、业务照常提交）',
          r.status_code == 302 and exists == 1, 'code=%s 项目存在=%s' % (r.status_code, exists))


def _cfg_client(**cfg):
    base = {'SECRET_KEY': C.DEFAULT_SECRET}
    base.update(cfg)
    return C.make_app(DB, **base).test_client()


def _batch4b_security(s_admin):
    """批次 4b 验收：改密/重置、强制改密、登录限速、会话失效、越权审计、上传上限配置化。"""
    # 0) 新用户密码最小长度
    uc0 = q1(DB, 'SELECT COUNT(*) FROM users')
    C.post(s_admin, BASE, '/admin/users/new',
           {'username': 'qa_short_pw', 'display_name': 'QA短密码', 'password': 'short', 'role': 'viewer'})
    check('4b安全', '新建用户密码不足 8 位应被拒绝',
          q1(DB, 'SELECT COUNT(*) FROM users WHERE username=?', ('qa_short_pw',)) == 0
          and q1(DB, 'SELECT COUNT(*) FROM users') == uc0, '短密码用户被创建')

    # 1) 自助改密 /change-password
    C.post(s_admin, BASE, '/admin/users/new',
           {'username': 'qa_pw_u', 'display_name': 'QA改密用户', 'password': 'Qa#123456', 'role': 'operator'})
    uid = q1(DB, 'SELECT id FROM users WHERE username=?', ('qa_pw_u',))
    check('4b安全', '新建用户使用 8 位以上密码可创建', uid is not None)
    s1, _ = C.login(BASE, 'qa_pw_u', 'Qa#123456')
    s2, _ = C.login(BASE, 'qa_pw_u', 'Qa#123456')
    check('4b安全', '改密页面登录后可访问',
          s1.get(BASE + '/change-password', allow_redirects=False).status_code == 200)
    base_audit = _audit_max_id()
    pw_data = {'current_password': 'Qa#123456', 'old_password': 'Qa#123456',
               'new_password': 'New#123456', 'confirm_password': 'New#123456',
               'new_password_confirm': 'New#123456'}
    r = C.post(s1, BASE, '/change-password', pw_data)
    check('4b安全', '改密成功（当前密码正确、新密码≥8、确认一致）', r.status_code == 302,
          'code=%s' % r.status_code)
    check('4b安全', '改密后旧密码失效', C.login(BASE, 'qa_pw_u', 'Qa#123456')[1].status_code == 200,
          '旧密码仍可登录')
    check('4b安全', '改密后新密码可登录', C.login(BASE, 'qa_pw_u', 'New#123456')[1].status_code == 302,
          '新密码不可登录')
    check('4b安全', '改密后其它旧会话失效',
          s2.get(BASE + '/projects', allow_redirects=False).status_code == 302)
    check('4b安全', '改密写审计 user.change_password',
          any('change_password' in str(x.get('action', '')) for x in _audit_rows(base_audit)),
          '未找到改密审计')

    # 2) 管理员重置密码 /admin/users/<id>/reset-password
    C.post(s_admin, BASE, '/admin/users/new',
           {'username': 'qa_rst_u', 'display_name': 'QA重置用户', 'password': 'Qa#123456', 'role': 'viewer'})
    uid_r = q1(DB, 'SELECT id FROM users WHERE username=?', ('qa_rst_u',))
    s_old, _ = C.login(BASE, 'qa_rst_u', 'Qa#123456')
    base_audit = _audit_max_id()
    r = C.post(s_admin, BASE, '/admin/users/%d/reset-password' % uid_r,
               {'password': 'Rst#123456', 'new_password': 'Rst#123456'})
    check('4b安全', '管理员重置密码成功', r.status_code == 302, 'code=%s' % r.status_code)
    check('4b安全', '重置后旧会话失效',
          s_old.get(BASE + '/projects', allow_redirects=False).status_code == 302)
    r_new = C.login(BASE, 'qa_rst_u', 'Rst#123456')[1]
    check('4b安全', '重置后强制改密（登录跳转 /change-password）',
          r_new.status_code == 302 and '/change-password' in r_new.headers.get('Location', ''),
          'loc=%s' % r_new.headers.get('Location'))
    check('4b安全', '重置密码写审计 user.reset_password',
          any('reset_password' in str(x.get('action', '')) for x in _audit_rows(base_audit)),
          '未找到重置审计')

    # 3) 强制改密：默认口令登录跳转改密页
    tc = _cfg_client(FORCE_DEFAULT_PASSWORD_CHANGE=True)
    r = tc.post('/login', data={'username': 'admin', 'password': 'admin123'}, follow_redirects=False)
    check('4b安全', '强制改密：默认口令登录跳转 /change-password',
          r.status_code == 302 and '/change-password' in r.headers.get('Location', ''),
          'loc=%s' % r.headers.get('Location'))

    # 4) 登录限速/锁定
    C.post(s_admin, BASE, '/admin/users/new',
           {'username': 'qa_lock_u', 'display_name': 'QA限速用户', 'password': 'Qa#123456', 'role': 'viewer'})
    tc = _cfg_client(LOGIN_THROTTLE_ENABLED=True)
    for _ in range(5):
        tc.post('/login', data={'username': 'qa_lock_u', 'password': 'wrong'}, follow_redirects=False)
    base_audit = _audit_max_id()
    r = tc.post('/login', data={'username': 'qa_lock_u', 'password': 'Qa#123456'}, follow_redirects=False)
    body = r.get_data(as_text=True)
    check('4b安全', '连续 5 次失败后登录被锁定（200+中文提示）',
          r.status_code == 200 and any(k in body for k in ('锁定', '稍后', '尝试')),
          'code=%s' % r.status_code)
    acts = [str(x.get('action', '')) for x in _audit_rows(0)]
    check('4b安全', '登录失败/锁定写审计（auth.login.failed/locked）',
          sum(1 for a in acts if 'login.failed' in a) >= 5
          and any('login.locked' in a for a in acts), '动作=%s' % acts[-5:])

    # 5) 越权尝试写审计 auth.denied
    _, pid_deny = create_project(s_admin, 'QA-DENY', 'QA越权审计', [('科目', '100', '0')])
    s_op, _ = C.login(BASE, 'jbr', '123456')
    base_audit = _audit_max_id()
    s_op.post(BASE + '/projects/%d/delete' % pid_deny, allow_redirects=False)
    denied = [x for x in _audit_rows(base_audit)
              if 'denied' in str(x.get('action', '')).lower() or str(x.get('result')) == 'denied']
    check('4b安全', '越权尝试写审计 auth.denied', bool(denied),
          '未找到越权审计')

    # 6) 上传上限配置化（MAX_UPLOAD_MB，默认 20MB 与 README 对齐）
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONUTF8'] = '1'
    env['SECRET_KEY'] = 'qa-upload-cfg-secret'
    env['MAX_UPLOAD_MB'] = '20'
    out_file = os.path.join(os.path.dirname(DB), 'upload_cfg.txt')
    code = ('from app import create_app; a = create_app(); '
            'print(a.config["MAX_CONTENT_LENGTH"])')
    with open(out_file, 'w', encoding='utf-8') as f:
        r = subprocess.run([sys.executable, '-c', code], cwd=C.PROJECT_ROOT,
                           env=env, stdout=f, stderr=subprocess.STDOUT, timeout=120)
    val = ''
    try:
        val = open(out_file, encoding='utf-8', errors='replace').read().strip()
    except Exception:
        pass
    nums = [ln.strip() for ln in val.splitlines() if ln.strip().isdigit()]
    check('4b安全', 'MAX_UPLOAD_MB 可配置且默认 20MB（与 README 对齐）',
          r.returncode == 0 and bool(nums) and int(nums[-1]) == 20 * 1024 * 1024,
          'returncode=%s output=%s' % (r.returncode, val[:120]))



def _tx_semantics(s_admin):
    """事务语义：业务回滚不落审计；关键审计失败业务失败；非关键降级见审计补充。"""
    s_admin, _ = C.login(BASE, 'admin', 'admin123')
    _, pid = create_project(s_admin, 'QA-TX', 'QA事务语义', [('科目', '1000', '0')])
    nid = node_ids(pid, 'first')[0]
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'apply', 'apply_amount': '300'})
    base = _audit_max_id()
    r = C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'pay', 'paid_amount': '99999'})
    rows = [x for x in _audit_rows(base) if 'node.pay' in str(x.get('action', ''))]
    check('事务语义', '业务校验失败回滚时不落审计',
          not rows and r.status_code in (200, 302), '新增 node.pay 审计=%d' % len(rows))

    conn = sqlite3.connect(DB, timeout=15)
    conn.execute('ALTER TABLE audit_logs RENAME TO audit_logs_bak')
    conn.commit()
    conn.close()
    try:
        st_before = q1(DB, 'SELECT status FROM payment_nodes WHERE id=?', (nid,))
        r = C.post(s_admin, BASE, '/nodes/%d/update' % nid,
                   {'action': 'invoice', 'invoice_amount': '10', 'invoice_no': 'FP-TX'})
        st_after = q1(DB, 'SELECT status FROM payment_nodes WHERE id=?', (nid,))
        check('事务语义', '关键动作审计写失败时业务失败并回滚',
              r.status_code >= 500 and st_after == st_before,
              'code=%s status=%s→%s' % (r.status_code, st_before, st_after))
    finally:
        conn = sqlite3.connect(DB, timeout=15)
        conn.execute('ALTER TABLE audit_logs_bak RENAME TO audit_logs')
        conn.commit()
        conn.close()


def _session_invalidation_cases(s_admin):
    """4b 会话失效补充：登出、停用后旧 Cookie 失效。"""
    s_admin, _ = C.login(BASE, 'admin', 'admin123')
    s1, _ = C.login(BASE, 'viewer', '123456')
    s1.post(BASE + '/logout', allow_redirects=False)
    check('会话失效', '登出后旧 Cookie 失效',
          s1.get(BASE + '/projects', allow_redirects=False).status_code == 302)
    C.post(s_admin, BASE, '/admin/users/new',
           {'username': 'qa_sess_u', 'display_name': 'QA会话用户', 'password': 'Qa#123456', 'role': 'viewer'})
    uid = q1(DB, 'SELECT id FROM users WHERE username=?', ('qa_sess_u',))
    if uid is not None:
        s2, _ = C.login(BASE, 'qa_sess_u', 'Qa#123456')
        C.post(s_admin, BASE, '/admin/users/%d/toggle' % uid)
        check('会话失效', '停用后旧会话失效',
              s2.get(BASE + '/projects', allow_redirects=False).status_code == 302)
    else:
        check('会话失效', '停用后旧会话失效', False, '测试用户创建失败')


def _soft_delete_cases(s_admin):
    """项目软删除 + 时间口径（批次 4c 验收，未实现部分 xfail）。"""
    s_admin, _ = C.login(BASE, 'admin', 'admin123')
    _, pid = create_project(s_admin, 'QA-SOFT', 'QA软删项目', [('科目', '1000', '0')])
    if pid is not None:
        nodes_before = q1(DB, 'SELECT COUNT(*) FROM payment_nodes WHERE project_id=?', (pid,))
        C.post(s_admin, BASE, '/projects/%d/delete' % pid)
        conn = sqlite3.connect(DB)
        cols = [r[1] for r in conn.execute('PRAGMA table_info(projects)')]
        conn.close()
        exists = q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (pid,))
        deleted_at = q1(DB, 'SELECT deleted_at FROM projects WHERE id=?', (pid,)) if 'deleted_at' in cols else None
        nodes_after = q1(DB, 'SELECT COUNT(*) FROM payment_nodes WHERE project_id=?', (pid,))
        page = s_admin.get(BASE + '/projects').text
        check('软删除', '删除后列表不可见且数据保留（软删）',
              exists == 1 and deleted_at is not None and 'QA软删项目' not in page
              and nodes_before == nodes_after,
              'exists=%s deleted_at=%s nodes=%s→%s' % (exists, deleted_at, nodes_before, nodes_after))
        page = s_admin.get(BASE + '/reports').text
        check('软删除', '删除后报表不可见', 'QA软删项目' not in page, '报表仍可见')
        trash = s_admin.get(BASE + '/projects?deleted=1', allow_redirects=False)
        check('软删除', 'admin 可通过 /projects?deleted=1 查看回收站',
              trash.status_code == 200 and 'QA软删项目' in trash.text,
              'code=%s' % trash.status_code)
        base = _audit_max_id()
        r = s_admin.post(BASE + '/projects/%d/restore' % pid, allow_redirects=False)
        acts = [str(x.get('action', '')) for x in _audit_rows(base)]
        check('软删除', '恢复后列表可见并写 project.restore 审计',
              r.status_code == 302 and 'QA软删项目' in s_admin.get(BASE + '/projects').text
              and any('project.restore' in a for a in acts), '动作=%s' % acts)

    _, pid_arch = create_project(s_admin, 'QA-ARCH', 'QA归档项目', [('科目', '1000', '0')])
    if pid_arch is not None:
        C.post(s_admin, BASE, '/projects/%d/status' % pid_arch, {'status': '已归档'})
        page = s_admin.get(BASE + '/projects?status=已归档').text
        check('软删除', '归档≠删除：归档项目仍在库且可按状态查询',
              q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (pid_arch,)) == 1
              and 'QA归档项目' in page)

    # 软删除不解绑合同；对已删除项目的合同回改应被拒
    _, ct_soft = upload(s_admin, SAMPLE_TXT, '软删合同.txt')
    if ct_soft:
        confirm_ct(s_admin, ct_soft, {'project_no': 'QA-SOFT-CT', 'contract_name': '软删合同项目',
                                      'original_amount': '165000', 'additional_amount': '0', 'tax_rate': '13%',
                                      'ratio_first': '30', 'ratio_progress': '52', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
        cpid = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-SOFT-CT',))
        if cpid:
            C.post(s_admin, BASE, '/projects/%d/delete' % cpid)
            bound = q1(DB, 'SELECT project_id FROM contract_files WHERE id=?', (ct_soft,))
            check('软删除', '软删除不解绑合同（contract_files.project_id 保持）', bound == cpid, bound)
            nodes_before = q1(DB, 'SELECT COUNT(*) FROM payment_nodes WHERE project_id=?', (cpid,))
            confirm_ct(s_admin, ct_soft, {'contract_name': '软删合同项目（改价）', 'original_amount': '100000',
                                          'additional_amount': '0', 'tax_rate': '13%',
                                          'ratio_first': '30', 'ratio_progress': '52', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
            nodes_after = q1(DB, 'SELECT COUNT(*) FROM payment_nodes WHERE project_id=?', (cpid,))
            check('软删除', '已删除项目的合同回改被拒（节点数不变）', nodes_before == nodes_after,
                  '%s→%s' % (nodes_before, nodes_after))

    # 时间口径：存储统一 UTC；审计 ts 与业务 created_at 差值 <5 分钟
    from datetime import datetime
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute('SELECT ts FROM audit_logs ORDER BY id DESC LIMIT 1').fetchone()
        ts = row['ts'] if row else None
    except sqlite3.Error:
        ts = None
    conn.close()
    created = q1(DB, 'SELECT created_at FROM projects ORDER BY id DESC LIMIT 1')
    diff_ok = False
    try:
        t1 = datetime.strptime(str(ts)[:19], '%Y-%m-%d %H:%M:%S')
        t2 = datetime.strptime(str(created)[:19], '%Y-%m-%d %H:%M:%S')
        diff_ok = abs((t1 - t2).total_seconds()) < 300
    except Exception:
        pass
    check('时间口径', '审计 ts 与业务 created_at 存储时区一致（UTC，差值<5 分钟）',
          diff_ok, 'audit=%s created=%s' % (ts, created))



def _archived_readonly_cases(s_admin):
    """批次 5：归档项目只读（编辑/收付款/合同回改被拒）。"""
    s_admin, _ = C.login(BASE, 'admin', 'admin123')
    _, pid = create_project(s_admin, 'QA-ARCH-RO', 'QA归档只读', [('科目', '10000', '0')])
    if pid is not None:
        nid = node_ids(pid, 'first')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % nid,
               {'action': 'apply', 'apply_amount': '3000', 'invoice_no': 'FP-RO', 'invoice_amount': '3000'})
        C.post(s_admin, BASE, '/projects/%d/status' % pid, {'status': '已归档'})
        C.post(s_admin, BASE, '/projects/%d/edit' % pid, {'name': 'QA归档只读-改名', 'status': '已归档'})
        check('归档只读', '归档项目编辑被拒（名称不变）',
              q1(DB, 'SELECT name FROM projects WHERE id=?', (pid,)) == 'QA归档只读')
        paid_before = q1(DB, 'SELECT paid_amount FROM payment_nodes WHERE id=?', (nid,))
        C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'pay', 'paid_amount': '100'})
        check('归档只读', '归档项目收付款被拒（金额不变）',
              q1(DB, 'SELECT paid_amount FROM payment_nodes WHERE id=?', (nid,)) == paid_before)

    # 合同回改：归档后不得修改金额/比例
    _, ct = upload(s_admin, SAMPLE_TXT, '归档合同.txt')
    if ct:
        confirm_ct(s_admin, ct, {'project_no': 'QA-CONF-RO', 'contract_name': '归档回改合同',
                                 'original_amount': '165000', 'additional_amount': '0', 'tax_rate': '13%',
                                 'ratio_first': '30', 'ratio_progress': '52', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
        cpid = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-CONF-RO',))
        if cpid:
            C.post(s_admin, BASE, '/projects/%d/status' % cpid, {'status': '已归档'})
            due_before = q1(DB, "SELECT due_amount FROM payment_nodes WHERE project_id=? AND node_type='first'", (cpid,))
            confirm_ct(s_admin, ct, {'contract_name': '归档回改合同（改价）', 'original_amount': '100000',
                                     'additional_amount': '0', 'tax_rate': '13%',
                                     'ratio_first': '30', 'ratio_progress': '52', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
            due_after = q1(DB, "SELECT due_amount FROM payment_nodes WHERE project_id=? AND node_type='first'", (cpid,))
            check('归档只读', '归档项目合同回改被拒（金额不变）',
                  due_before == due_after, 'due %s→%s' % (due_before, due_after))



def _batch6_export_import(s_admin):
    """批次 6a 导出验收（导入经用户确认不在上线范围，已移出回归）。"""
    s_admin, _ = C.login(BASE, 'admin', 'admin123')
    candidates = ['/reports/export', '/reports/export.xlsx', '/export', '/projects/export']
    found = None
    for path in candidates:
        r = s_admin.get(BASE + path, allow_redirects=False)
        if r.status_code == 200 and (
                'spreadsheet' in r.headers.get('Content-Type', '') or r.content[:2] == b'PK'):
            found = (path, r)
            break
    check('导出', '存在 Excel 导出接口（admin 可下载 xlsx）', found is not None,
          '候选路径均不可用：%s' % candidates)
    if found:
        path, resp = found
        rows = []
        try:
            from openpyxl import load_workbook
            import io as _io
            wb = load_workbook(_io.BytesIO(resp.content))
            rows = list(wb.active.iter_rows(values_only=True))
        except Exception as e:
            check('导出', '导出文件可被 openpyxl 解析', False, repr(e))
        flat = ' '.join(str(c) for row in rows[:3] for c in row if c is not None)
        check('导出', '导出字段与页面一致（项目编号/项目名称/金额）',
              all(k in flat for k in ('项目编号', '项目名称')), flat[:120])
        header = next((' '.join(str(c) for c in row if c is not None)
                       for row in rows if any('项目编号' in str(c) for c in row if c is not None)), '')
        check('导出', '导出含三本账列（申请/开票/付款，CR-05 需求⑥改名后）',
              all(k in header for k in ('申请金额', '开票金额', '付款金额')), header[:160])
        check('导出', '导出金额为两位小数（Decimal 口径）',
              any(isinstance(c, (int, float)) and abs(round(float(c), 2) - float(c)) < 1e-9
                  for row in rows for c in row), '未发现两位小数金额')
        cnt_all = q1(DB, 'SELECT COUNT(*) FROM projects')
        page_all = s_admin.get(BASE + path).text
        check('导出', '导出筛选条件生效（不限条件导出全部项目）',
              len(rows) >= min(cnt_all, 2), 'rows=%d projects=%d' % (len(rows), cnt_all))
        sv, _ = C.login(BASE, 'viewer', '123456')
        check('导出', 'viewer 可导出', sv.get(BASE + path, allow_redirects=False).status_code == 200)
        check('导出', '未登录用户导出被拒',
              requests.get(BASE + path, allow_redirects=False).status_code in (301, 302, 401, 403))
        base_audit = _audit_max_id()
        s_admin.get(BASE + path)
        acts = [str(x.get('action', '')) for x in _audit_rows(base_audit)]
        check('导出', '导出写审计', any('export' in a for a in acts), '动作=%s' % acts)






def _node_vals(nid):
    row = q(DB, 'SELECT due_amount,applied_amount,invoice_amount,paid_amount,status FROM payment_nodes WHERE id=?', (nid,))[0]
    return dict(due=d2(row[0]), applied=d2(row[1]), invoice=d2(row[2]),
                paid=d2(row[3]), status=row[4])


def _batch8_change_cases(s_admin):
    """CR-04 合同变更：冻结已付节点、差额按未付节点原应付比例分摊、尾差归集、两段确认、审计。"""
    _, pid = create_project(s_admin, 'QA-CHG', 'QA变更项目', [('合同价款', '165000', '0')])
    if pid is None:
        check('变更', '合同变更入口可用', False, '测试项目创建失败')
        return
    iid = item_ids(pid)[0]
    nid = node_ids(pid, 'first')[0]
    # 先让首付节点发生完整业务（申请→开票→付款），作为冻结节点
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'apply', 'apply_amount': '49500'})
    C.post(s_admin, BASE, '/nodes/%d/update' % nid,
           {'action': 'invoice', 'invoice_amount': '49500', 'invoice_no': 'FP-CHG'})
    C.post(s_admin, BASE, '/nodes/%d/update' % nid,
           {'action': 'pay', 'paid_amount': '49500', 'pay_date': '2026-10-23'})
    before = _node_vals(nid)
    records_before = q1(DB, 'SELECT COUNT(*) FROM payment_records WHERE node_id=?', (nid,))
    due_before = {nt: _node_vals(node_ids(pid, nt)[0])['due']
                  for nt in ('first', 'progress', 'acceptance', 'warranty')}

    def node_sum():
        return d2(q1(DB, 'SELECT SUM(due_amount) FROM payment_nodes WHERE project_id=?', (pid,)) or 0)

    def node_due(nt):
        return _node_vals(node_ids(pid, nt)[0])['due']

    # 1) 变更增加 165000 → 185000：冻结已付节点，其余按原应付比例分摊
    r1, r2 = contract_change(s_admin, pid, {iid: '185000'})
    check('变更', '变更需两段确认（先出差异清单，第二次才落库）',
          r1.status_code == 200 and r2 is not None and r2.status_code == 302
          and abs(node_sum() - 185000) < 0.01,
          'r1=%s r2=%s 合计=%.2f' % (r1.status_code, getattr(r2, 'status_code', None), node_sum()))
    after_frozen = _node_vals(nid)
    check('变更', '变更增加：已付节点应付/已付/开票/状态全部冻结',
          after_frozen['due'] == before['due'] and after_frozen['paid'] == before['paid']
          and after_frozen['invoice'] == before['invoice'] and after_frozen['status'] == before['status']
          and q1(DB, 'SELECT COUNT(*) FROM payment_records WHERE node_id=?', (nid,)) == records_before,
          'before=%s after=%s' % (before, after_frozen))
    check('变更', '变更增加：节点应付合计=新总额 185,000', abs(node_sum() - 185000) < 0.01,
          '合计=%.2f' % node_sum())
    spread = [node_due(nt) for nt in ('progress', 'acceptance', 'warranty')]
    weight_sum = due_before['progress'] + due_before['acceptance'] + due_before['warranty']
    rem = d2('135500')
    expected = [d2(rem * due_before[nt] / weight_sum)
                for nt in ('progress', 'acceptance', 'warranty')]
    check('变更', '变更增加：未付节点按原应付比例分摊（85800:24750:4950）',
          all(abs(a - b) < 0.02 for a, b in zip(spread, expected))
          and abs(sum(spread) - rem) < 0.01, '%s 期望≈%s' % (spread, expected))
    check('变更', '变更增加：差额体现为未申请 135,500（应付-已申请）且未付=0',
          abs(d2(q1(DB, 'SELECT SUM(CASE WHEN due_amount-applied_amount>0 '
                          'THEN due_amount-applied_amount ELSE 0 END) '
                          'FROM payment_nodes WHERE project_id=?', (pid,))) - 135500) < 0.01
          and abs(d2(q1(DB, 'SELECT SUM(CASE WHEN applied_amount-paid_amount>0 '
                           'THEN applied_amount-paid_amount ELSE 0 END) '
                           'FROM payment_nodes WHERE project_id=?', (pid,)))) < 0.01)
    check('变更', '变更增加：合同总额=原金额+增补=185,000',
          d2(q1(DB, 'SELECT SUM(original_amount+additional_amount) FROM project_items WHERE project_id=?', (pid,))) == d2('185000'))

    # 2) 变更减少：→ 100000（> 已付应付 49500，允许；增补为负 -65000）
    r1, r2 = contract_change(s_admin, pid, {iid: '100000'})
    check('变更', '变更减少：应付下降且已付保留（增补为负被接受）',
          abs(node_sum() - 100000) < 0.01
          and _node_vals(nid)['paid'] == before['paid'],
          '合计=%.2f 已付=%s' % (node_sum(), _node_vals(nid)['paid']))
    check('变更', '变更减少：增补金额记为负数 -65,000',
          d2(q1(DB, 'SELECT additional_amount FROM project_items WHERE id=?', (iid,))) == d2('-65000'),
          'additional=%s' % q1(DB, 'SELECT additional_amount FROM project_items WHERE id=?', (iid,)))
    rem_sum = sum(node_due(nt) for nt in ('progress', 'acceptance', 'warranty'))
    check('变更', '变更减少：未付节点合计=新总额-冻结合计（50,500）',
          abs(rem_sum - 50500) < 0.01, '未付合计=%.2f' % rem_sum)

    # 3) 变更后总额 < 已付应付 → 阻断，库不变
    sum_before = node_sum()
    r1, r2 = contract_change(s_admin, pid, {iid: '40000'})
    check('变更', '新总额小于已付节点应付合计时阻断（库不变）',
          r2 is None and abs(node_sum() - sum_before) < 0.01,
          'r1=%s r2=%s 合计=%.2f' % (r1.status_code, getattr(r2, 'status_code', None), node_sum()))

    # 4) 总额≤0 被拒绝，库不变
    r1, r2 = contract_change(s_admin, pid, {iid: '0'})
    check('变更', '总额≤0 的变更被拒绝且库不变',
          r2 is None and abs(node_sum() - sum_before) < 0.01,
          'r1=%s r2=%s 合计=%.2f' % (r1.status_code, getattr(r2, 'status_code', None), node_sum()))

    # 5) 尾差归质保金：100000.05 → 节点合计恰等于合同总额
    contract_change(s_admin, pid, {iid: '100000.05'})
    total3 = node_sum()
    contract_total = d2(q1(DB, 'SELECT SUM(original_amount+additional_amount) FROM project_items WHERE project_id=?', (pid,)))
    first3, prog3, acc3 = (node_due(nt) for nt in ('first', 'progress', 'acceptance'))
    warr3 = node_due('warranty')
    check('变更', '尾差归质保金后节点合计=合同总额',
          total3 == contract_total and abs(warr3 - (contract_total - first3 - prog3 - acc3)) < 0.005,
          '合计=%s 合同总额=%s 质保金=%.2f' % (total3, contract_total, warr3))

    # 6) 审计：project.contract_change 且有 before/after 与冻结标记
    chg_rows = [x for x in _audit_rows(0)
                if 'contract_change' in str(x.get('action', ''))]
    check('变更', '变更写审计 project.contract_change 且含 before/after',
          bool(chg_rows) and any(not _empty_json(x.get('before_json'))
                                 and not _empty_json(x.get('after_json')) for x in chg_rows),
          '动作=%s' % [x.get('action') for x in chg_rows][:3])

    # 7) 已开票 > 变更后应付 → 阻断
    _, pid2 = create_project(s_admin, 'QA-CHG-INV', 'QA变更开票阻断', [('合同价款', '10000', '0')])
    if pid2:
        iid2 = item_ids(pid2)[0]
        n_first, n_prog = node_ids(pid2, 'first')[0], node_ids(pid2, 'progress')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % n_first, {'action': 'pay', 'paid_amount': '3000', 'pay_date': '2026-10-23'})
        C.post(s_admin, BASE, '/nodes/%d/update' % n_prog,
               {'action': 'invoice', 'invoice_amount': '5200', 'invoice_no': 'FP-CHG-INV'})
        r1, r2 = contract_change(s_admin, pid2, {iid2: '6000'})
        check('变更', '已开票大于变更后应付时阻断', r2 is None,
              'r1=%s r2=%s' % (r1.status_code, getattr(r2, 'status_code', None)))
        check('变更', '阻断时节点金额保持不变',
              _node_vals(n_prog)['due'] == d2('5200') and _node_vals(n_prog)['invoice'] == d2('5200'),
              _node_vals(n_prog))


def _three_books_cases(s_admin):
    """CR-04 三本账：6 种操作顺序、同维多次累计、超累计拒绝、一次性 token。"""
    from itertools import permutations
    AMT = '100'
    for idx, order in enumerate(permutations(('apply', 'invoice', 'pay'))):
        no = 'QA-TB-%d' % idx
        _, pid = create_project(s_admin, no, 'QA三本账%d' % idx, [('科目', '1000', '0')])
        if pid is None:
            check('三本账', '%s 顺序：项目创建成功' % '-'.join(order), False, '创建失败')
            continue
        nid = node_ids(pid, 'first')[0]
        codes = []
        for action in order:
            data = {'action': action}
            if action == 'apply':
                data['apply_amount'] = AMT
            elif action == 'invoice':
                data.update({'invoice_amount': AMT, 'invoice_no': 'FP-TB-%d-%s' % (idx, action)})
            else:
                data.update({'paid_amount': AMT, 'pay_date': '2026-10-23'})
            codes.append(C.post(s_admin, BASE, '/nodes/%d/update' % nid, data).status_code)
        vals = _node_vals(nid)
        check('三本账', '任意顺序均可登记：%s' % '→'.join(order),
              vals['applied'] == d2(AMT) and vals['invoice'] == d2(AMT)
              and vals['paid'] == d2(AMT) and 500 not in codes and vals['status'] == '部分付款',
              'codes=%s vals=%s' % (codes, vals))

    # 同一维度多次部分累计（首付节点应付 3000 = 10000×30%）
    _, pid = create_project(s_admin, 'QA-TB-MULTI', 'QA多次累计', [('科目', '10000', '0')])
    nid = node_ids(pid, 'first')[0]
    for _ in range(3):
        C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'apply', 'apply_amount': '500'})
    for _ in range(2):
        C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'invoice', 'invoice_amount': '500', 'invoice_no': 'FP-MULTI'})
    for _ in range(4):
        C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'pay', 'paid_amount': '250', 'pay_date': '2026-10-23'})
    vals = _node_vals(nid)
    check('三本账', '同一维度可多次部分累计（申请 1500 / 开票 1000 / 付款 1000）',
          vals['applied'] == d2(1500) and vals['invoice'] == d2(1000) and vals['paid'] == d2(1000),
          vals)

    # 超累计拒绝（最后一笔恰好到应付可以，再多 1 分拒绝）
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'apply', 'apply_amount': '1500'})
    ok_exact = _node_vals(nid)['applied'] == d2(3000)  # 1500 + 1500 = 应付 3000
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'apply', 'apply_amount': '0.01'})
    over = _node_vals(nid)['applied']
    check('三本账', '累计申请恰好补到应付时可成功', ok_exact, ok_exact)
    check('三本账', '累计申请超过应付时拒绝（库不变）', over == d2(3000), 'applied=%s' % over)
    # 再多 1 分拒绝（已到应付）
    C.post(s_admin, BASE, '/nodes/%d/update' % nid, {'action': 'apply', 'apply_amount': '0.01'})
    check('三本账', '累计已等于应付时再多 1 分拒绝',
          _node_vals(nid)['applied'] == d2(3000), 'applied=%s' % _node_vals(nid)['applied'])

    # 一次性 token：同一 token 重复提交只成功一次
    _, pid3 = create_project(s_admin, 'QA-TB-TOKEN', 'QA重复提交', [('科目', '10000', '0')])
    nid3 = node_ids(pid3, 'first')[0]
    tok = C.node_tokens(s_admin, BASE, pid3)[(nid3, 'pay')]
    r_a = s_admin.post(BASE + '/nodes/%d/update' % nid3,
                       data={'action': 'pay', 'paid_amount': '100', 'confirm_token': tok},
                       allow_redirects=False)
    paid_1 = _node_vals(nid3)['paid']
    r_b = s_admin.post(BASE + '/nodes/%d/update' % nid3,
                       data={'action': 'pay', 'paid_amount': '100', 'confirm_token': tok},
                       allow_redirects=False)
    recs = q1(DB, 'SELECT COUNT(*) FROM payment_records WHERE node_id=?', (nid3,))
    check('三本账', '重复提交同一 token 只成功一次（无重复流水）',
          paid_1 == d2(100) and _node_vals(nid3)['paid'] == d2(100) and recs == 1,
          'r_a=%s r_b=%s paid=%s recs=%s' % (r_a.status_code, r_b.status_code, _node_vals(nid3)['paid'], recs))
    # 无 token 直接 POST 被拒
    C.post(s_admin, BASE, '/nodes/%d/update' % nid3, {'action': 'pay', 'paid_amount': '100', 'confirm_token': ''})
    check('三本账', '缺少一次性 token 的节点动作被拒绝', _node_vals(nid3)['paid'] == d2(100))


def _ratio_required_cases(s_admin):
    """CR-04：新建项目 4 个比例必填、无默认值、合计须 100%（容差 ±0.01%）。"""

    def new_form(no):
        data = {'project_no': no, 'name': 'QA比例必填',
                'item_name': ['科目'], 'original_amount': ['100000'], 'tax_rate': ['6%']}
        data.update(C.NODE_TYPES_FORM)  # CR-07 ②：节点勾选必填，先满足它才能测比例口径
        return data

    r = C.post(s_admin, BASE, '/projects/new', new_form('QA-RATIO-NONE'))
    check('比例', '未填比例时新建项目被拒绝（无默认值）',
          q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-RATIO-NONE',)) is None,
          'code=%s 项目已生成' % r.status_code)

    bad = new_form('QA-RATIO-98')
    bad.update({'ratio_first': '30', 'ratio_progress': '50', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
    C.post(s_admin, BASE, '/projects/new', bad)
    check('比例', '比例合计 98% 时拒绝',
          q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-RATIO-98',)) is None)

    neg = new_form('QA-RATIO-NEG')
    neg.update({'ratio_first': '-10', 'ratio_progress': '92', 'ratio_acceptance': '15', 'ratio_warranty': '3'})
    C.post(s_admin, BASE, '/projects/new', neg)
    neg_pid = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-RATIO-NEG',))
    neg_due = q1(DB, "SELECT due_amount FROM payment_nodes WHERE project_id=? AND node_type='first'", (neg_pid,)) if neg_pid else None
    check('比例', '负比例被拒绝', neg_pid is None or float(neg_due or 0) >= 0,
          '生成负数应付=%s' % neg_due)

    good = new_form('QA-RATIO-OK')
    good.update(C.RATIO_FORM)
    r_ok = C.post(s_admin, BASE, '/projects/new', good)
    pid = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-RATIO-OK',))
    nsum = d2(q1(DB, 'SELECT SUM(due_amount) FROM payment_nodes WHERE project_id=?', (pid,))) if pid else None
    check('比例', '填全 30/52/15/3 后可创建且节点合计=100,000',
          r_ok.status_code == 302 and nsum == d2('100000'), 'code=%s nsum=%s' % (r_ok.status_code, nsum))
    # 合同变更逐科目输入：某科目留空 → 拒绝且库不变
    if pid:
        iid = item_ids(pid)[0]
        before_total = d2(q1(DB, 'SELECT SUM(original_amount+additional_amount) FROM project_items WHERE project_id=?', (pid,)))
        r_bad = C.post(s_admin, BASE, '/projects/%d/contract-change' % pid, {'item_total_%d' % iid: ''})
        after_total = d2(q1(DB, 'SELECT SUM(original_amount+additional_amount) FROM project_items WHERE project_id=?', (pid,)))
        check('比例', '合同变更未填科目新总额时拒绝且库不变',
              r_bad.status_code == 200 and before_total == after_total == d2('100000'),
              'code=%s before=%s after=%s' % (r_bad.status_code, before_total, after_total))


def _stale_token_cases(s_admin):
    """需求⑤（原 bug#5）：令牌曾存会话 Cookie 被撑爆 → 「操作已失效」且刷新不恢复。

    现为无状态 HMAC + 防重放表：Cookie 不再随节点数增长，刷新后页面令牌立即可用。
    """
    # 3 个科目 → 12 个节点（复现规模：旧实现每次刷新签发 36 个令牌、Cookie 增约 1KB）
    _, pid = create_project(s_admin, 'QA-TOK-COOKIE', 'QA令牌会话',
                            [('科目A', '10000', '0'), ('科目B', '10000', '0'), ('科目C', '10000', '0')])
    if pid is None:
        check('令牌', '测试项目创建成功', False, '创建失败')
        return
    url = BASE + '/projects/%d' % pid
    nid = node_ids(pid, 'first')[0]

    def apply_token(html):
        pairs = dict(((int(n), a), t) for n, a, t in C.NODE_FORM_RE.findall(html))
        return pairs.get((nid, 'apply'))

    def submit(tok):
        return sess.post(BASE + '/nodes/%d/update' % nid,
                         data={'action': 'apply', 'apply_amount': '10',
                               'apply_no': C.next_apply_no(),
                               'confirm_token': tok},
                         allow_redirects=False)

    # 独立会话，避免影响其他用例的 Cookie
    sess, _ = C.login(BASE, 'admin', 'admin123')
    # 对照：首屏签发的令牌可直接提交
    r0 = sess.get(url, timeout=30)
    submit(apply_token(r0.text))
    check('令牌', '首屏签发的令牌可正常提交（对照）', _node_vals(nid)['applied'] == d2(10),
          'applied=%s' % _node_vals(nid)['applied'])

    # 连续刷新详情页：会话 Cookie 不得随签发令牌线性增长（旧实现会超浏览器上限被丢弃）
    drops, last_html = 0, ''
    for _ in range(12):
        resp, dropped = C.browser_get(sess, url)
        drops += 1 if dropped else 0
        last_html = resp.text
    check('令牌', '详情页连续刷新 12 次不撑爆会话 Cookie（≤%d 字节）' % C.COOKIE_LIMIT,
          drops == 0, '被浏览器丢弃 %d 次，最后 Cookie=%d 字节'
          % (drops, len(sess.cookies.get('session') or '')))

    # 刷新后页面上的令牌应立即可用（即「刷新即可恢复操作」）
    before = _node_vals(nid)['applied']
    submit(apply_token(last_html))
    page = sess.get(url, timeout=30).text
    check('令牌', '刷新后页面上的令牌立即可用（刷新即可恢复操作）',
          _node_vals(nid)['applied'] == before + d2(10),
          '刷新后仍未生效：%s' % ('操作已失效' if '操作已失效' in page else 'applied 未增加'))
    # 旧令牌在刷新后依旧一次性（写请求不因刷新复活）
    first_tok = apply_token(r0.text)
    if first_tok:
        before2 = _node_vals(nid)['applied']
        submit(first_tok)
        check('令牌', '已用过的令牌刷新后仍不可重放',
              _node_vals(nid)['applied'] == before2, _node_vals(nid)['applied'])
    # §8.4.1 T-8.4-1/2：节点数不影响会话 Cookie（24 节点项目 = 8 科目 × 3）
    _, pid24 = create_project(s_admin, 'QA-TOK-24', 'QA令牌24节点',
                              [('S%d' % i, '10000', '0') for i in range(8)])
    if pid24:
        u24 = BASE + '/projects/%d' % pid24
        s24, _ = C.login(BASE, 'admin', 'admin123')
        r1 = s24.get(u24, timeout=60)
        size1 = len(s24.cookies.get('session') or '')
        for _ in range(10):
            s24.get(u24, timeout=60)
        size10 = len(s24.cookies.get('session') or '')
        check('令牌', '24 节点项目首次打开 Cookie < 4000 字节（浏览器上限 4093）',
              size1 < 4000 and r1.status_code == 200, '%d 字节' % size1)
        check('令牌', '连续打开详情页 10 次 Cookie 不随节点数累积（≤首次+200B）',
              size10 <= size1 + 200, '%d→%d 字节' % (size1, size10))


def _token_semantics_cases(s_admin):
    """CR-05 §8.4：业务校验失败不烧令牌 / 令牌绑定会话 / 并发双击只成功一次。"""
    _, pid = create_project(s_admin, 'QA-TOK-SEM', 'QA令牌语义',
                            [('科目A', '10000', '0'), ('科目B', '10000', '0')])
    if pid is None:
        check('令牌', '语义测试项目创建成功', False, '创建失败')
        return
    url = BASE + '/projects/%d' % pid
    n1, n2, n3 = node_ids(pid)[0], node_ids(pid)[1], node_ids(pid)[2]

    def token_of(html, nid, action):
        pairs = dict(((int(n), a), t) for n, a, t in C.NODE_FORM_RE.findall(html))
        return pairs.get((nid, action))

    def submit(sess, nid, tok, amount='10'):
        return sess.post(BASE + '/nodes/%d/update' % nid,
                         data={'action': 'pay', 'paid_amount': amount,
                               'confirm_token': tok},
                         allow_redirects=False)

    sess, _ = C.login(BASE, 'admin', 'admin123')
    html = sess.get(url, timeout=60).text

    # §8.4.2-1：业务校验失败（超应付）不应烧掉令牌，同页改小金额仍可提交
    tok = token_of(html, n1, 'pay')
    submit(sess, n1, tok, '999999')
    rejected = _node_vals(n1)['paid'] == d2(0)
    submit(sess, n1, tok, '10')
    check('令牌', '业务校验失败（超应付）后同一令牌仍可提交合法金额',
          rejected and _node_vals(n1)['paid'] == d2(10),
          '首次被拒=%s，重试后 paid=%s（应先校验后消费，校验失败不烧令牌）'
          % (rejected, _node_vals(n1)['paid']))

    # §8.4.2-2：令牌绑定登录会话，另一会话（同用户另一次登录）拿到也用不了
    sess2, _ = C.login(BASE, 'admin', 'admin123')
    tok2 = token_of(sess2.get(url, timeout=60).text, n2, 'pay')
    submit(sess, n2, tok2)
    check('令牌', '令牌绑定会话：其它会话签发的令牌被拒（防登出/换设备重放）',
          _node_vals(n2)['paid'] == d2(0), 'paid=%s' % _node_vals(n2)['paid'])

    # §8.4.2-3：并发双击同一令牌，只成功一次、无重复副作用、无 500
    tok3 = token_of(html, n3, 'pay')
    before = _node_vals(n3)['paid']
    results = []

    def fire():
        results.append(submit(sess, n3, tok3))

    ths = [threading.Thread(target=fire) for _ in range(2)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    after = _node_vals(n3)['paid']
    codes = [r.status_code for r in results]
    check('令牌', '并发双击同一令牌只成功一次（无 500、金额只加一次）',
          after == before + d2(10) and all(c < 500 for c in codes),
          'paid %s→%s，状态码 %s' % (before, after, codes))


def _cr05_cases(s_admin):
    """CR-05 需求③单号必填 / 需求④一张申请多笔付款 / 需求⑥节点字段改名。"""
    _, pid = create_project(s_admin, 'QA-CR05', 'QA申请单与多笔付款',
                            [('CRM', '10000', '0'), ('OA', '10000', '0')])
    if pid is None:
        check('CR05', '测试项目创建成功', False, '创建失败')
        return
    url = BASE + '/projects/%d' % pid
    first, second = node_ids(pid, 'first')[0], node_ids(pid, 'first')[1]

    def node_post(sess, nid, data):
        """直发节点表单：显式校验单号/说明，绕开自动补单号。"""
        data = dict(data)
        if 'confirm_token' not in data:
            action = (data.get('action') or '').strip()
            data['confirm_token'] = C.node_tokens(sess, BASE, pid).get((nid, action))
        return sess.post(BASE + '/nodes/%d/update' % nid, data=data,
                         allow_redirects=True, timeout=120)

    def page(sess):
        return sess.get(url, timeout=60).text

    # ---------- 需求③：申请单号人工必填 + 说明停用 ----------
    applied0 = _node_vals(first)['applied']
    r = node_post(s_admin, first, {'action': 'apply', 'apply_amount': '10'})
    check('CR05③', '申请缺单号被拒（库不变、提示含「单号」）',
          _node_vals(first)['applied'] == applied0 and '单号' in r.text,
          'applied=%s code=%s' % (_node_vals(first)['applied'], r.status_code))
    for bad, label in (('   ', '单号全空白'), ('A' * 65, '单号超 64 字符')):
        before = _node_vals(first)['applied']
        r = node_post(s_admin, first, {'action': 'apply', 'apply_amount': '10',
                                       'apply_no': bad})
        check('CR05③', '%s 被拒（库不变）' % label,
              _node_vals(first)['applied'] == before and '单号' in r.text,
              'applied=%s' % _node_vals(first)['applied'])
    # Q3：不限字符集（含中文/符号/空格内部）应被接受，仅去首尾空白
    free_no = '首付/1-2_3 号'
    before = _node_vals(first)['applied']
    r = node_post(s_admin, first, {'action': 'apply', 'apply_amount': '10',
                                   'apply_no': free_no})
    stored_free = q1(DB, 'SELECT apply_no FROM payment_applications WHERE node_id=? '
                         'ORDER BY id DESC LIMIT 1', (first,))
    check('CR05③', '单号不限字符集（中文/符号/内部空格均可）',
          _node_vals(first)['applied'] == before + d2(10) and stored_free == free_no,
          'applied=%s stored=%r' % (_node_vals(first)['applied'], stored_free))
    # 正常单号 + 说明字段应被忽略（需求③取消「说明」）
    before_ok = _node_vals(first)['applied']
    dup_no = C.next_apply_no('QA-DUP')
    r = node_post(s_admin, first, {'action': 'apply', 'apply_amount': '100',
                                   'apply_no': dup_no, 'description': '旧说明不应入库'})
    stored_desc = q1(DB, 'SELECT description FROM payment_applications WHERE apply_no=?',
                     (dup_no,))
    check('CR05③', '正常单号可申请且说明字段被忽略（不再入库）',
          _node_vals(first)['applied'] == before_ok + d2(100) and not stored_desc,
          'applied=%s description=%r' % (_node_vals(first)['applied'], stored_desc))
    before = _node_vals(first)['applied']
    r = node_post(s_admin, first, {'action': 'apply', 'apply_amount': '100',
                                   'apply_no': dup_no})
    check('CR05③', '重复单号被拒（提示已存在、库不变）',
          _node_vals(first)['applied'] == before and '已存在' in r.text,
          'applied=%s' % _node_vals(first)['applied'])
    trim_no = C.next_apply_no('QA-TRIM')
    r = node_post(s_admin, first, {'action': 'apply', 'apply_amount': '10',
                                   'apply_no': '  %s  ' % trim_no})
    stored = q1(DB, 'SELECT apply_no FROM payment_applications WHERE node_id=? '
                    'ORDER BY id DESC LIMIT 1', (first,))
    check('CR05③', '单号首尾空白被去空白后入库',
          stored == trim_no, 'stored=%r' % (stored,))
    html = page(s_admin)
    check('CR05③', '节点登记表单不再有「说明」输入框',
          'name="description"' not in html)

    # ---------- 需求④：申请单列表 + 增加付款 ----------
    # 用「申请 100 元」那张申请单（dup_no），剩余可付 100
    app_id = q1(DB, 'SELECT id FROM payment_applications WHERE apply_no=?', (dup_no,))
    check('CR05④', '项目详情有「付款申请单」卡与列头（单号/申请/已付/笔数）',
          all(k in html for k in ('付款申请单', '申请单号', '申请金额', '已付金额',
                                  '剩余可付', '付款笔数', '增加付款')))

    def add_payment(sess, app_id_, amount, action_node):
        tok = C.node_tokens(sess, BASE, pid).get((action_node, 'pay'))
        return sess.post(BASE + '/applications/%d/payments' % app_id_,
                         data={'paid_amount': str(amount), 'confirm_token': tok},
                         allow_redirects=False, timeout=60)

    paid0 = _node_vals(first)['paid']
    r = add_payment(s_admin, app_id, '40', first)
    rec = q1(DB, 'SELECT application_id FROM payment_records WHERE node_id=? '
                 'ORDER BY id DESC LIMIT 1', (first,))
    check('CR05④', '增加付款成功：流水关联申请单、节点已付增加',
          _node_vals(first)['paid'] == paid0 + d2(40) and rec == app_id,
          'paid=%s record.application_id=%s' % (_node_vals(first)['paid'], rec))
    paid1 = _node_vals(first)['paid']
    add_payment(s_admin, app_id, '60', first)
    check('CR05④', '多笔付款累计到申请金额允许',
          _node_vals(first)['paid'] == paid1 + d2(60),
          'paid=%s' % _node_vals(first)['paid'])
    # 申请金额已付满：令牌仍在但服务端以「剩余可付」为核心再校验
    paid2 = _node_vals(first)['paid']
    r = add_payment(s_admin, app_id, '0.01', first)
    check('CR05④', '付款超过申请单剩余可付被拒（库不变）',
          _node_vals(first)['paid'] == paid2,
          'paid=%s' % _node_vals(first)['paid'])
    last_pay = q1(DB, 'SELECT COUNT(*) FROM payment_records WHERE application_id=?',
                  (app_id,))
    check('CR05④', '申请单付款笔数与流水一致（2 笔）', last_pay == 2, 'records=%s' % last_pay)
    # 无申请的节点仍可直接付款（CR-04 口径保留）
    before = _node_vals(second)['paid']
    node_post(s_admin, second, {'action': 'pay', 'paid_amount': '10'})
    check('CR05④', '无申请单的节点仍可直接付款',
          _node_vals(second)['paid'] == before + d2(10),
          'paid=%s' % _node_vals(second)['paid'])
    # 权限：viewer 不能增加付款
    sv, _ = C.login(BASE, 'viewer', '123456')
    before_v = _node_vals(first)['paid']
    rv = add_payment(sv, app_id, '10', first)
    check('CR05④', 'viewer 增加付款被拒（库不变）',
          rv.status_code in (302, 403) and _node_vals(first)['paid'] == before_v,
          'code=%s paid=%s' % (rv.status_code, _node_vals(first)['paid']))

    # ---------- 需求⑥：字段改名与派生值 ----------
    from app.nodes import payment_state, invoice_state
    states = [
        (payment_state(d2(1000), d2(0), d2(0)), '未申请'),
        (payment_state(d2(1000), d2(1000), d2(0)), '已申请'),
        (payment_state(d2(1000), d2(1000), d2(500)), '部分付款'),
        (payment_state(d2(1000), d2(1000), d2(1000)), '已付款'),
    ]
    check('CR05⑥', '「付款」派生值四态正确（未申请/已申请/部分付款/已付款）',
          all(got == want for got, want in states), str(states))
    inv = [(invoice_state(d2(1000), d2(0)), '未开票'),
           (invoice_state(d2(1000), d2(500)), '已开票')]
    check('CR05⑥', '「发票」派生值两态正确（未开票/已开票）',
          all(got == want for got, want in inv), str(inv))
    html2 = page(s_admin)
    check('CR05⑥', '详情页列头改为「付款」「发票」且删除「已付款」列',
          '>付款<' in html2 and '>发票<' in html2 and '<th>已付款</th>' not in html2)
    # 造一个「已申请未付款」节点，四态都能在页面上看到
    third = node_ids(pid, 'progress')[0]
    node_post(s_admin, third, {'action': 'apply', 'apply_amount': '10',
                               'apply_no': C.next_apply_no('QA-STATE')})
    html3 = page(s_admin)
    check('CR05⑥', '页面展示派生值（未申请/已申请/部分付款均有出现）',
          all(k in html3 for k in ('未申请', '已申请', '部分付款')))


def _shot_cases(s_admin):
    """CR-05 需求①：按模板上传三张关键信息截图（①②必传、③选传、分类型 OCR、原图对照）。"""
    import io
    import json
    from PIL import Image, ImageDraw, ImageFont

    def _font(size=46):
        for fp in (r'C:\Windows\Fonts\simhei.ttf', r'C:\Windows\Fonts\msyh.ttc',
                   r'C:\Windows\Fonts\simsun.ttc'):
            if os.path.exists(fp):
                try:
                    return ImageFont.truetype(fp, size)
                except OSError:
                    pass
        return None

    def png_bytes(lines, solid=False):
        """生成白底中文截图；solid=True 时整张纯色（模拟无法识别）。"""
        im = Image.new('RGB', (1500, 620), 'white' if not solid else (250, 250, 250))
        if not solid:
            draw = ImageDraw.Draw(im)
            font = _font()
            y = 40
            for text in lines:
                if font:
                    draw.text((50, y), text, font=font, fill='black')
                else:
                    draw.text((50, y), text, fill='black')
                y += 92
        buf = io.BytesIO()
        im.save(buf, 'PNG')
        return buf.getvalue()

    def shots_upload(files):
        data = {}
        for shot_type, (name, blob) in files.items():
            data['shot_' + shot_type] = (name, blob, 'image/png')
        return C.post(s_admin, BASE, '/contracts/shots', files=data)

    AMOUNT_PNG = png_bytes(['合同总金额：165000.00 元', '税率：13%',
                            '合同名称：QA 截图识别合同'])
    PAY_PNG = png_bytes(['首付款 40%', '进度款 50%', '验收款 8%', '质保金 2%',
                         '付款方式：银行转账'])
    WARR_PNG = png_bytes(['质保期：36 个月', '质保金比例 2%'])
    BLANK_PNG = png_bytes([], solid=True)

    cnt0 = q1(DB, 'SELECT COUNT(*) FROM contract_files')

    # ①② 必传：只传①
    r = shots_upload({'amount': ('amount.png', AMOUNT_PNG)})
    cnt1 = q1(DB, 'SELECT COUNT(*) FROM contract_files')
    check('CR05①', '仅传①（缺付款条件截图）被拒且不建合同记录',
          r.status_code == 302 and cnt1 == cnt0, 'code=%s cnt=%s→%s'
          % (r.status_code, cnt0, cnt1))
    # 格式白名单：PDF 冒充截图被拒
    r = C.post(s_admin, BASE, '/contracts/shots',
               files={'shot_amount': ('a.pdf', b'%PDF-1.4 fake', 'application/pdf'),
                      'shot_payment': ('b.png', PAY_PNG, 'image/png')})
    check('CR05①', '非图片格式（.pdf）被拒且不建合同记录',
          r.status_code == 302 and q1(DB, 'SELECT COUNT(*) FROM contract_files') == cnt0,
          'code=%s' % r.status_code)
    # 大小上限：>10MB 被拒
    big = b'\x89PNG' + b'\x00' * (11 * 1024 * 1024)
    r = shots_upload({'amount': ('big.png', big), 'payment': ('pay.png', PAY_PNG)})
    check('CR05①', '单张截图超过 10MB 被拒且不建合同记录',
          r.status_code == 302 and q1(DB, 'SELECT COUNT(*) FROM contract_files') == cnt0,
          'code=%s' % r.status_code)
    # ①② 必传已满足、③ 选传：不传③也能进入确认页
    r = shots_upload({'amount': ('amount.png', AMOUNT_PNG),
                      'payment': ('payment.png', PAY_PNG)})
    new_ct = q1(DB, 'SELECT id FROM contract_files ORDER BY id DESC LIMIT 1')
    two_shots = q(DB, 'SELECT shot_type FROM contract_screenshots WHERE contract_id=? '
                      'ORDER BY id', (new_ct,))
    check('CR05①', '①②必传即通过、③选传可缺省（合同 source=shots，含 2 张截图）',
          r.status_code == 302 and '/contracts/%d/confirm' % new_ct in r.headers.get('Location', '')
          and [row[0] for row in two_shots] == ['amount', 'payment'],
          'loc=%s shots=%s' % (r.headers.get('Location'), two_shots))

    # 三张截图（含③）：分类型 OCR + 定向识别
    r = shots_upload({'amount': ('amount.png', AMOUNT_PNG),
                      'payment': ('payment.png', PAY_PNG),
                      'warranty': ('warranty.png', WARR_PNG)})
    ct = q1(DB, 'SELECT id FROM contract_files ORDER BY id DESC LIMIT 1')
    rows = q(DB, 'SELECT shot_type, ocr_status, mime, file_size, stored_path '
                 'FROM contract_screenshots WHERE contract_id=? ORDER BY id', (ct,))
    status = {row[0]: row[1] for row in rows}
    check('CR05①', '三张截图分类型入库（amount/payment/warranty，OCR 均成功）',
          [row[0] for row in rows] == ['amount', 'payment', 'warranty']
          and all(v == 'ok' for v in status.values()), str(status))
    check('CR05①', '截图原件落盘且记录 MIME/大小',
          all(row[2] == 'image/png' and (row[3] or 0) > 0 and '/shots/%d/' % ct in row[4]
              for row in rows), str(rows[:2]))
    check('CR05①', '截图识别进入确认页（redirect /contracts/<id>/confirm）',
          r.status_code == 302 and '/contracts/%d/confirm' % ct in r.headers.get('Location', ''),
          'loc=%s' % r.headers.get('Location'))

    result = json.loads(q1(DB, 'SELECT result_json FROM contract_files WHERE id=?', (ct,)) or '{}')
    ratios = {nt: (result.get('ratios') or {}).get(nt, {}).get('value')
              for nt in ('first', 'progress', 'acceptance', 'warranty')}
    check('CR05①', '截图①只认金额、②只认比例（金额 165000，比例 40/50/8/2）',
          abs(float(result.get('contract_amount') or 0) - 165000) < 0.01
          and ratios == {'first': 0.4, 'progress': 0.5, 'acceptance': 0.08,
                         'warranty': 0.02},
          'amount=%s ratios=%s' % (result.get('contract_amount'), ratios))
    check('CR05①', '截图③识别质保期（36 个月）并填到确认页字段',
          result.get('warranty_months') == 36, 'warranty_months=%s' % result.get('warranty_months'))

    page = s_admin.get(BASE + '/contracts/%d/confirm' % ct, timeout=60).text
    shot_ids = [row[0] for row in q(DB, 'SELECT id FROM contract_screenshots '
                                        'WHERE contract_id=? ORDER BY id', (ct,))]
    check('CR05①', '确认页可对照原图（3 张缩略图 + 原图链接 + 「对照」提示）',
          all(('/contracts/shots/%d/image' % sid) in page for sid in shot_ids)
          and page.count('<img') >= 3 and '对照' in page)
    check('CR05①', '确认页回填识别值（金额/税率/36 个月）',
          '165000' in page and '13' in page and 'warranty_months' in page and '36' in page)

    # 原图回显权限与响应头
    img_url = BASE + '/contracts/shots/%d/image' % shot_ids[0]
    ri = s_admin.get(img_url, timeout=60)
    check('CR05①', 'admin 可取原图（200 + image/png + no-store）',
          ri.status_code == 200 and ri.headers.get('Content-Type', '').startswith('image/png')
          and 'no-store' in (ri.headers.get('Cache-Control') or ''),
          'code=%s ct=%s cc=%s' % (ri.status_code, ri.headers.get('Content-Type'),
                                   ri.headers.get('Cache-Control')))
    s_view, _ = C.login(BASE, 'viewer', '123456')
    rv = s_view.get(img_url, timeout=60)
    check('CR05①', 'viewer 不可查看截图原图（403）', rv.status_code == 403,
          'code=%s' % rv.status_code)
    ra = requests.get(img_url, timeout=60, allow_redirects=False)
    check('CR05①', '未登录访问原图被重定向到登录页',
          ra.status_code in (301, 302) and 'login' in ra.headers.get('Location', ''),
          'code=%s loc=%s' % (ra.status_code, ra.headers.get('Location')))

    # 确认建项目：比例/质保期写入项目，图片在项目详情可见
    no = 'QA-SHOT-PROJ'
    rc = confirm_ct(s_admin, ct, {
        'contract_name': 'QA 截图项目', 'project_no': no,
        'original_amount': '165000', 'additional_amount': '0', 'tax_rate': '13%',
        'ratio_first': '40', 'ratio_progress': '50', 'ratio_acceptance': '8',
        'ratio_warranty': '2', 'warranty_months': '36',
        'confirmed_ok': '1'})
    pid = q1(DB, 'SELECT id FROM projects WHERE project_no=?', (no,))
    check('CR05①', '截图识别结果确认后新建项目成功', rc.status_code == 302 and pid,
          'code=%s pid=%s' % (rc.status_code, pid))
    if pid:
        months = q1(DB, 'SELECT warranty_months FROM projects WHERE id=?', (pid,))
        due = {row[0]: row[1] for row in q(
            DB, 'SELECT node_type, due_amount FROM payment_nodes WHERE project_id=?',
            (pid,))}
        check('CR05①', '识别出的质保期写入项目且节点金额按识别比例生成',
              months == 36 and abs(float(due.get('first') or 0) - 66000) < 0.02
              and abs(float(due.get('warranty') or 0) - 3300) < 0.02,
              'months=%s due=%s' % (months, due))
        detail = s_admin.get(BASE + '/projects/%d' % pid, timeout=60).text
        linked = q1(DB, 'SELECT COUNT(*) FROM contract_screenshots WHERE project_id=?', (pid,))
        check('CR05①', '项目详情可直接看到合同截图（卡片 + 3 张缩略图）',
              '合同截图' in detail and all(
                  ('/contracts/shots/%d/image' % sid) in detail for sid in shot_ids)
              and linked == 3, 'linked=%s' % linked)
        # 验收后质保到期 = 验收日 + 36 个月
        C.post(s_admin, BASE, '/projects/%d/acceptance' % pid,
               {'acceptance_date': '2026-03-10'})
        w = str(q1(DB, 'SELECT warranty_due_date FROM projects WHERE id=?', (pid,)))
        check('CR05①', '项目质保到期按识别出的 36 个月推算（2026-03-10→2029-03-10）',
              w == '2029-03-10', w)

    # OCR 全失败兜底：①② 均识别不到时必须人工核对勾选，勾选后才能提交
    r = shots_upload({'amount': ('blank1.png', BLANK_PNG),
                      'payment': ('blank2.png', BLANK_PNG)})
    ct_bad = q1(DB, 'SELECT id FROM contract_files ORDER BY id DESC LIMIT 1')
    bad_status = [row[0] for row in q(
        DB, 'SELECT ocr_status FROM contract_screenshots WHERE contract_id=?', (ct_bad,))]
    page_bad = s_admin.get(BASE + '/contracts/%d/confirm' % ct_bad, timeout=60).text
    check('CR05①', '①②均 OCR 失败时确认页提示人工对照原图填写',
          all(v != 'ok' for v in bad_status) and '人工' in page_bad and '对照原图' in page_bad,
          str(bad_status))
    base_data = {'contract_name': 'QA 人工兜底', 'project_no': 'QA-SHOT-MANUAL',
                 'original_amount': '1000', 'additional_amount': '0', 'tax_rate': '6%',
                 'ratio_first': '30', 'ratio_progress': '52', 'ratio_acceptance': '15',
                 'ratio_warranty': '3'}
    r_no_manual = confirm_ct(s_admin, ct_bad, dict(base_data))
    no_manual_pid = q1(DB, 'SELECT id FROM projects WHERE project_no=?',
                       ('QA-SHOT-MANUAL',))
    check('CR05①', '未勾选「人工录入已核对」时拒绝提交（不生成项目）',
          r_no_manual.status_code == 200 and not no_manual_pid
          and '人工' in r_no_manual.text, 'code=%s' % r_no_manual.status_code)
    r_manual = confirm_ct(s_admin, ct_bad, dict(base_data, manual_confirm='1'))
    manual_pid = q1(DB, 'SELECT id FROM projects WHERE project_no=?',
                    ('QA-SHOT-MANUAL',))
    check('CR05①', '勾选人工核对后可提交并生成项目（OCR 失败不阻断人工兜底）',
          r_manual.status_code == 302 and manual_pid,
          'code=%s pid=%s' % (r_manual.status_code, manual_pid))


def _cr05_final_cases(s_admin):
    """CR-05 最终版补充：② 质保期展开 / ③ 单号边界 / ⑤ 令牌过期与绑定 / ⑥ 两道上限 / ① 兜底与冲突。"""
    import io

    # ---------- ② 质保期：多档月份、月末对齐、非法值、编辑重算、导出 ----------
    def warranty_due(pid):
        return str(q1(DB, 'SELECT warranty_due_date FROM projects WHERE id=?', (pid,)))

    def warranty_node_due(pid):
        return str(q1(DB, "SELECT due_date FROM payment_nodes WHERE project_id=? "
                               "AND node_type='warranty'", (pid,)))

    for months, want in ((6, '2026-09-10'), (24, '2028-03-10'), (60, '2031-03-10')):
        _, pw = create_project(s_admin, 'QA-WARR-%d' % months, 'QA质保%d月' % months,
                               [('科目', '1000', '0')], warranty_months=months)
        if pw:
            C.post(s_admin, BASE, '/projects/%d/acceptance' % pw,
                   {'acceptance_date': '2026-03-10'})
            check('CR05②', '质保期 %d 个月：验收 2026-03-10 → 到期 %s（项目与质保金节点同源）'
                  % (months, want),
                  warranty_due(pw) == want and warranty_node_due(pw) == want,
                  '项目=%s 节点=%s' % (warranty_due(pw), warranty_node_due(pw)))
        else:
            check('CR05②', '质保期 %d 个月项目创建成功' % months, False, '创建失败')

    # 月末对齐：1/31 + 1 月 = 2/28（闰年 2028 → 2/29）
    _, p1 = create_project(s_admin, 'QA-WARR-MEND', 'QA质保月末', [('科目', '1000', '0')],
                           warranty_months=1)
    _, p2 = create_project(s_admin, 'QA-WARR-LEAP', 'QA质保闰年', [('科目', '1000', '0')],
                           warranty_months=1)
    if p1 and p2:
        C.post(s_admin, BASE, '/projects/%d/acceptance' % p1, {'acceptance_date': '2026-01-31'})
        C.post(s_admin, BASE, '/projects/%d/acceptance' % p2, {'acceptance_date': '2028-01-31'})
        check('CR05②', '质保期 1 个月月末对齐：2026-01-31→2026-02-28、2028-01-31→2028-02-29',
              warranty_due(p1) == '2026-02-28' and warranty_due(p2) == '2028-02-29',
              '%s / %s' % (warranty_due(p1), warranty_due(p2)))

    # 非法值：0 / -1 / 601 / abc / 2.5 均拒绝且不建项目
    bad_ok = True
    details = []
    for bad in ('0', '-1', '601', 'abc', '2.5'):
        no = 'QA-WARR-BAD'
        r = C.post(s_admin, BASE, '/projects/new',
                   dict(C.RATIO_FORM, project_no=no, name='QA非法质保',
                        item_name='科目', original_amount='1000', warranty_months=bad))
        created = q1(DB, 'SELECT id FROM projects WHERE project_no=?', (no,))
        details.append('%s:code=%s,pid=%s' % (bad, r.status_code, created))
        if r.status_code != 200 or created:
            bad_ok = False
    check('CR05②', '质保期非法值（0/-1/601/abc/2.5）均被拒且不建项目', bad_ok, '; '.join(details))

    # 编辑页修改质保期 → 到期日与质保金节点日期重算 + 审计体现
    _, pe = create_project(s_admin, 'QA-WARR-EDIT', 'QA质保编辑', [('科目', '1000', '0')],
                           warranty_months=36)
    if pe:
        C.post(s_admin, BASE, '/projects/%d/acceptance' % pe, {'acceptance_date': '2026-03-10'})
        before_due = warranty_due(pe)
        status = q1(DB, 'SELECT status FROM projects WHERE id=?', (pe,))
        C.post(s_admin, BASE, '/projects/%d/edit' % pe,
               {'name': 'QA质保编辑', 'status': status, 'acceptance_date': '2026-03-10',
                'warranty_months': '24'})
        after_due = warranty_due(pe)
        audit_after = q1(DB, "SELECT after_json FROM audit_logs WHERE action='project.edit' "
                             "AND object_id=? ORDER BY id DESC LIMIT 1", (pe,)) or ''
        check('CR05②', '编辑质保期 36→24 个月：到期日与质保金节点重算（2029-03-10→2028-03-10）',
              before_due == '2029-03-10' and after_due == '2028-03-10'
              and warranty_node_due(pe) == '2028-03-10',
              '%s→%s 节点=%s' % (before_due, after_due, warranty_node_due(pe)))
        check('CR05②', '编辑质保期写入审计（before/after 含 warranty_months）',
              '"warranty_months":24' in audit_after.replace(' ', ''),
              audit_after[:160])

    # 空质保期 + 已登记验收：不推算、不出现 36 默认，页面提示补填
    _, pn = create_project(s_admin, 'QA-WARR-EMPTY2', 'QA未填质保2', [('科目', '1000', '0')])
    if pn:
        C.post(s_admin, BASE, '/projects/%d/acceptance' % pn, {'acceptance_date': '2026-03-10'})
        page = s_admin.get(BASE + '/projects/%d' % pn, timeout=60).text
        check('CR05②', '空质保期已登记验收：到期为空且页面提示补填（不写死 36 个月）',
              warranty_due(pn) == 'None' and ('补填' in page or '未填写' in page or '未填' in page),
              'due=%s 提示=%s' % (warranty_due(pn),
                                  '有' if ('补填' in page or '未填写' in page) else '无'))

    # 合同变更不改日期：warranty_months / warranty_due_date / 质保金节点 due_date 均不变
    _, pc = create_project(s_admin, 'QA-WARR-CHG', 'QA质保+变更', [('科目', '100000', '0')],
                           warranty_months=36)
    if pc:
        C.post(s_admin, BASE, '/projects/%d/acceptance' % pc, {'acceptance_date': '2026-03-10'})
        d0, n0 = warranty_due(pc), warranty_node_due(pc)
        iid = item_ids(pc)[0]
        r1, r2 = contract_change(s_admin, pc, {iid: '120000'})
        d1, n1 = warranty_due(pc), warranty_node_due(pc)
        chg_after = q1(DB, "SELECT after_json FROM audit_logs "
                           "WHERE action='project.contract_change' AND object_id=? "
                           "ORDER BY id DESC LIMIT 1", (pc,)) or ''
        check('CR05②', '合同变更不改质保期与日期（到期日/质保金节点日期不变）',
              r2 is not None and r2.status_code == 302 and d0 == d1 and n0 == n1,
              'r2=%s 到期 %s→%s 节点 %s→%s' % (getattr(r2, 'status_code', None), d0, d1, n0, n1))
        check('CR05②', '合同变更审计保留质保期口径（warranty_months 未变）',
              'warranty_months' in chg_after and 'due_dates_untouched' in chg_after,
              chg_after[:160])

    # 导出含「质保期（月）」列（项目明细导出；报表总览不含单项目字段）
    try:
        from openpyxl import load_workbook
        pid_exp = pe or pc or pn
        resp = s_admin.get(BASE + '/projects/%d/export.xlsx' % pid_exp, timeout=120) \
            if pid_exp else None
        if resp is None or resp.status_code != 200:
            resp = s_admin.get(BASE + '/reports/export.xlsx', timeout=120)
        wb = load_workbook(io.BytesIO(resp.content))
        texts = []
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                texts.extend(str(v) for v in row if v is not None)
        check('CR05②', '导出 workbook 含「质保期（月）」列', any('质保期' in t for t in texts),
              'sheets=%s' % wb.sheetnames)
    except Exception as exc:  # noqa: BLE001
        check('CR05②', '导出 workbook 含「质保期（月）」列', False, repr(exc))

    # ---------- ③ 单号：允许中文（Q3）、64 字符边界 ----------
    _, pq = create_project(s_admin, 'QA-APPLY-CN', 'QA单号中文', [('科目', '1000', '0')])
    if pq:
        nid = node_ids(pq, 'first')[0]
        tok = C.node_tokens(s_admin, BASE, pq).get((nid, 'apply'))
        C.post(s_admin, BASE, '/nodes/%d/update' % nid,
               {'action': 'apply', 'apply_amount': '10', 'apply_no': '申请单-中文01',
                'confirm_token': tok}, allow_redirects=True)
        stored = q1(DB, 'SELECT apply_no FROM payment_applications ORDER BY id DESC LIMIT 1')
        check('CR05③', '申请单号允许中文（仅长度+唯一，不限制字符集）',
              stored == '申请单-中文01', 'stored=%r' % (stored,))
        tok64 = C.node_tokens(s_admin, BASE, pq).get((nid, 'apply'))
        C.post(s_admin, BASE, '/nodes/%d/update' % nid,
               {'action': 'apply', 'apply_amount': '10', 'apply_no': 'A' * 64,
                'confirm_token': tok64}, allow_redirects=True)
        stored64 = q1(DB, 'SELECT apply_no FROM payment_applications ORDER BY id DESC LIMIT 1')
        check('CR05③', '申请单号 64 字符（边界）可提交', stored64 == 'A' * 64,
              'len=%s' % (len(stored64 or ''),))
        tok_cn64 = C.node_tokens(s_admin, BASE, pq).get((nid, 'apply'))
        cn64 = '首付' * 32  # 64 个汉字（按字符计，非字节）
        C.post(s_admin, BASE, '/nodes/%d/update' % nid,
               {'action': 'apply', 'apply_amount': '10', 'apply_no': cn64,
                'confirm_token': tok_cn64}, allow_redirects=True)
        stored_cn64 = q1(DB, 'SELECT apply_no FROM payment_applications ORDER BY id DESC LIMIT 1')
        check('CR05③', '申请单号 64 个汉字（按字符计）可提交', stored_cn64 == cn64,
              'len=%s' % (len(stored_cn64 or ''),))

    # ---------- ⑤ 令牌：节点/动作不匹配不消费、过期拒绝、已提交提示、消费记录 ----------
    _, pt = create_project(s_admin, 'QA-TOK-FIN', 'QA令牌最终', [('科目', '10000', '0')])
    if pt:
        url = BASE + '/projects/%d' % pt
        nid = node_ids(pt, 'first')[0]
        toks = C.node_tokens(s_admin, BASE, pt)
        apply_tok = toks.get((nid, 'apply'))
        before = _node_vals(nid)
        r = C.post(s_admin, BASE, '/nodes/%d/update' % nid,
                   {'action': 'pay', 'paid_amount': '10', 'confirm_token': apply_tok},
                   allow_redirects=True)
        check('CR05⑤', '动作不匹配（apply 令牌用于付款）被拒且库不变',
              _node_vals(nid)['paid'] == d2(0) and '失效' in r.text,
              'paid=%s' % _node_vals(nid)['paid'])
        C.post(s_admin, BASE, '/nodes/%d/update' % nid,
               {'action': 'apply', 'apply_amount': '10', 'apply_no': C.next_apply_no('QA-TOK'),
                'confirm_token': apply_tok}, allow_redirects=True)
        check('CR05⑤', '动作不匹配被拒后原令牌仍可用（校验失败不消费）',
              _node_vals(nid)['applied'] == before['applied'] + d2(10),
              'applied=%s' % _node_vals(nid)['applied'])
        replay_tok = C.node_tokens(s_admin, BASE, pt).get((nid, 'pay'))
        C.post(s_admin, BASE, '/nodes/%d/update' % nid,
               {'action': 'pay', 'paid_amount': '10', 'confirm_token': replay_tok},
               allow_redirects=True)
        rr = C.post(s_admin, BASE, '/nodes/%d/update' % nid,
                    {'action': 'pay', 'paid_amount': '10', 'confirm_token': replay_tok},
                    allow_redirects=True)
        check('CR05⑤', '同一令牌二次提交被拒且提示「已提交」（金额只加一次）',
              _node_vals(nid)['paid'] == d2(10) and '已提交' in rr.text,
              'paid=%s 提示=%s' % (_node_vals(nid)['paid'], '有' if '已提交' in rr.text else '无'))
        cnt = q1(DB, 'SELECT COUNT(*) FROM node_action_tokens')
        check('CR05⑤', '已消费令牌登记到 node_action_tokens（jti 防重放表有记录）', cnt >= 2,
              'rows=%s' % cnt)

        # Chief 追补：同一 token 换单号二次提交也必须被拒（防重放与业务字段无关）
        tok_swap = C.node_tokens(s_admin, BASE, pt).get((nid, 'apply'))
        applied_swap0 = _node_vals(nid)['applied']
        apps_swap0 = q1(DB, 'SELECT COUNT(*) FROM payment_applications WHERE node_id=?', (nid,))
        C.post(s_admin, BASE, '/nodes/%d/update' % nid,
               {'action': 'apply', 'apply_amount': '10',
                'apply_no': C.next_apply_no('QA-SWAPA'), 'confirm_token': tok_swap},
               allow_redirects=True)
        rs = C.post(s_admin, BASE, '/nodes/%d/update' % nid,
                    {'action': 'apply', 'apply_amount': '10',
                     'apply_no': C.next_apply_no('QA-SWAPB'), 'confirm_token': tok_swap},
                    allow_redirects=True)
        apps_swap1 = q1(DB, 'SELECT COUNT(*) FROM payment_applications WHERE node_id=?', (nid,))
        check('CR05⑤', '同一令牌换单号二次提交也被拒（防重放与业务字段无关，无新增申请单）',
              _node_vals(nid)['applied'] == applied_swap0 + d2(10)
              and apps_swap1 == apps_swap0 + 1 and '已提交' in rs.text,
              'applied=%s 申请单 %s→%s 提示=%s' % (
                  _node_vals(nid)['applied'], apps_swap0, apps_swap1,
                  '有' if '已提交' in rs.text else '无'))

        # 过期：注入 1 秒 TTL（Chief 口径：配置项 NODE_TOKEN_TTL_MINUTES，默认 30 分钟；不改系统时间）
        import time as _time
        from app import routes as R
        key = 'NODE_TOKEN_TTL_MINUTES'
        old_cfg = APP.config.get(key, '<unset>')
        old_ttl = getattr(R, 'NODE_TOKEN_TTL', None)
        default_ttl = APP.config.get(key, '<unset>')
        check('CR05⑤', '令牌 TTL 走配置 NODE_TOKEN_TTL_MINUTES 且默认 30 分钟',
              default_ttl not in ('<unset>', None) and abs(float(default_ttl) - 30) < 1e-6,
              'NODE_TOKEN_TTL_MINUTES=%r' % (default_ttl,))
        expired_rejected, rexp = False, None
        try:
            APP.config[key] = 1.0 / 60.0  # 1 秒
            if old_ttl is not None:
                R.NODE_TOKEN_TTL = 1
            html = s_admin.get(url, timeout=60).text
            exp_tok = dict(((int(n), a), t)
                           for n, a, t in C.NODE_FORM_RE.findall(html)).get((nid, 'apply'))
            before2 = _node_vals(nid)['applied']
            # TTL 是整数秒比较：sleep 1.4s 时 age 可能仍算 1 秒 → 未过期（偶发误报），
            # 睡 2.6s 保证 age≥2 > max_age=1，确定性过期。
            _time.sleep(2.6)
            rexp = C.post(s_admin, BASE, '/nodes/%d/update' % nid,
                          {'action': 'apply', 'apply_amount': '10',
                           'apply_no': C.next_apply_no('QA-EXP'), 'confirm_token': exp_tok},
                          allow_redirects=True)
            expired_rejected = (_node_vals(nid)['applied'] == before2
                                and '过期' in (rexp.text or ''))
        finally:
            if old_cfg == '<unset>':
                APP.config.pop(key, None)
            else:
                APP.config[key] = old_cfg
            if old_ttl is not None:
                R.NODE_TOKEN_TTL = old_ttl
        check('CR05⑤', '过期令牌被拒（1 秒 TTL 注入后提示过期、库不变）', expired_rejected,
              'applied=%s 提示=%s' % (_node_vals(nid)['applied'],
                                      '过期' if '过期' in (rexp.text if rexp else '') else '无'))
        new_tok = C.node_tokens(s_admin, BASE, pt).get((nid, 'apply'))
        before3 = _node_vals(nid)['applied']
        C.post(s_admin, BASE, '/nodes/%d/update' % nid,
               {'action': 'apply', 'apply_amount': '10', 'apply_no': C.next_apply_no('QA-OK'),
                'confirm_token': new_tok}, allow_redirects=True)
        check('CR05⑤', 'TTL 恢复后重新打开详情页签发的新令牌可正常提交',
              _node_vals(nid)['applied'] == before3 + d2(10),
              'applied=%s' % _node_vals(nid)['applied'])

    # ---------- ⑥ 申请单付款同时受节点应付上限约束 ----------
    _, ps = create_project(s_admin, 'QA-APP-CAP', 'QA申请单上限', [('科目', '1000', '0')])
    if ps:
        nid = node_ids(ps, 'first')[0]  # 应付 300
        tok = C.node_tokens(s_admin, BASE, ps).get((nid, 'apply'))
        C.post(s_admin, BASE, '/nodes/%d/update' % nid,
               {'action': 'apply', 'apply_amount': '200',
                'apply_no': C.next_apply_no('QA-CAP'), 'confirm_token': tok},
               allow_redirects=True)
        app_id = q1(DB, 'SELECT id FROM payment_applications WHERE node_id=? '
                        'ORDER BY id DESC LIMIT 1', (nid,))
        tok = C.node_tokens(s_admin, BASE, ps).get((nid, 'pay'))
        C.post(s_admin, BASE, '/nodes/%d/update' % nid,
               {'action': 'pay', 'paid_amount': '250', 'confirm_token': tok},
               allow_redirects=True)
        tok = C.node_tokens(s_admin, BASE, ps).get((nid, 'pay'))
        rc = s_admin.post(BASE + '/applications/%d/payments' % app_id,
                          data={'paid_amount': '100', 'confirm_token': tok},
                          allow_redirects=False, timeout=60)
        paid = _node_vals(nid)['paid']
        check('CR05⑥', '申请单剩余可付足够但超节点应付时仍被拒（节点口径优先）',
              paid == d2(250) and rc.status_code in (302, 400),
              'paid=%s code=%s' % (paid, rc.status_code))
        # 导出申请单列：已付金额/付款笔数、无「说明」（申请单明细在项目导出里）
        try:
            from openpyxl import load_workbook
            resp = s_admin.get(BASE + '/projects/%d/export.xlsx' % ps, timeout=120)
            if resp.status_code != 200:
                resp = s_admin.get(BASE + '/reports/export.xlsx', timeout=120)
            wb = load_workbook(io.BytesIO(resp.content))
            rows = [list(r) for ws in wb.worksheets for r in ws.iter_rows(values_only=True)]
            app_head = next((r for r in rows if any(v == '申请单号' for v in r)), None)
            head = [str(v) for v in (app_head or []) if v is not None]
            check('CR05⑥', '导出申请单列含已付金额/付款笔数且不含「说明」',
                  '已付金额' in head and '付款笔数' in head and '说明' not in head, str(head))
        except Exception as exc:  # noqa: BLE001
            check('CR05⑥', '导出申请单列含已付金额/付款笔数且不含「说明」', False, repr(exc))

    # ---------- ① 旧单文件入口兜底、冲突以截图①为准、路径穿越、重新识别、③缺失手填 ----------
    r_old, ct_old = upload(s_admin, SAMPLE_TXT, 'sample.txt')
    check('CR05①', '旧单文件上传入口保留（兜底）：txt 合同仍可进入确认页',
          r_old.status_code == 302 and ct_old, 'code=%s ct=%s'
          % (r_old.status_code, ct_old))
    if ct_old:
        rc_old = confirm_ct(s_admin, ct_old, {
            'contract_name': 'QA旧入口项目', 'project_no': 'QA-CT-OLD',
            'original_amount': '165000', 'additional_amount': '0', 'tax_rate': '6%',
            'ratio_first': '30', 'ratio_progress': '52', 'ratio_acceptance': '15',
            'ratio_warranty': '3'})
        old_pid = q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-CT-OLD',))
        check('CR05①', '旧单文件入口确认后正常建项目（兜底路径可用）',
              rc_old.status_code == 302 and old_pid, 'code=%s pid=%s'
              % (rc_old.status_code, old_pid))

    # 截图①②冲突：① 金额与② 文本里的金额不一致，以 ① 为准
    def _png(lines, solid=False):
        from PIL import Image, ImageDraw, ImageFont
        font = None
        for fp in (r'C:\Windows\Fonts\simhei.ttf', r'C:\Windows\Fonts\msyh.ttc'):
            if os.path.exists(fp):
                try:
                    font = ImageFont.truetype(fp, 46)
                    break
                except OSError:
                    pass
        im = Image.new('RGB', (1500, 620), 'white' if not solid else (250, 250, 250))
        draw = ImageDraw.Draw(im)
        y = 40
        for text in lines:
            draw.text((50, y), text, font=font, fill='black')
            y += 92
        buf = io.BytesIO()
        im.save(buf, 'PNG')
        return buf.getvalue()

    amt_one = _png(['合同总金额：165000.00 元', '税率：13%'])
    pay_conflict = _png(['合同总金额：999.00 元', '首付款 30%', '进度款 52%',
                         '验收款 15%', '质保金 3%'])
    r = C.post(s_admin, BASE, '/contracts/shots',
               files={'shot_amount': ('a.png', amt_one, 'image/png'),
                      'shot_payment': ('p.png', pay_conflict, 'image/png')})
    ct_c = q1(DB, 'SELECT id FROM contract_files ORDER BY id DESC LIMIT 1')
    import json as _json
    res_c = _json.loads(q1(DB, 'SELECT result_json FROM contract_files WHERE id=?',
                           (ct_c,)) or '{}')
    check('CR05①', '金额冲突以截图①为准（①=165000，②里的 999 不覆盖）',
          abs(float(res_c.get('contract_amount') or 0) - 165000) < 0.01,
          'amount=%s' % res_c.get('contract_amount'))
    shots_c = q(DB, 'SELECT id, stored_path FROM contract_screenshots WHERE contract_id=? '
                    'ORDER BY id', (ct_c,))
    check('CR05①', '截图落盘路径在 uploads/shots/<contract_id>/ 内（文件名穿越被消除）',
          all('/shots/%d/' % ct_c in row[1] and '..' not in row[1] for row in shots_c),
          str([row[1] for row in shots_c]))
    rr = C.post(s_admin, BASE, '/contracts/%d/rerun' % ct_c, {})
    shots_after = q1(DB, 'SELECT COUNT(*) FROM contract_screenshots WHERE contract_id=?', (ct_c,))
    rerun_audit = q1(DB, "SELECT COUNT(*) FROM audit_logs WHERE action='contract.rerun' "
                         "AND object_id=?", (ct_c,))
    check('CR05①', '重新识别（rerun）可用：截图数不变、写 contract.rerun 审计',
          rr.status_code == 302 and shots_after == 2 and (rerun_audit or 0) >= 1,
          'code=%s shots=%s audit=%s' % (rr.status_code, shots_after, rerun_audit))
    page_c = s_admin.get(BASE + '/contracts/%d/confirm' % ct_c, timeout=60).text
    check('CR05①', '未上传③时确认页质保期字段留空可手填（提示未识别/手工填写）',
          'name="warranty_months"' in page_c
          and any(k in page_c for k in ('未识别', '手工填写', '手填')),
          '字段=%s' % ('有' if 'name="warranty_months"' in page_c else '无'))


def _cr06_cases(s_admin):
    """CR-06 付款口径（未付=申请-已付、未申请=应付-申请）与合同变更冻结口径。

    口径见 `docs/change-request-06.md` v1.0：冻结对象改为 has_business
    （申请/开票/付款任一发生）；三个异常数（超付申请/超应付/超额申请）互不替代。
    """
    import io as _io
    import shutil as _shutil
    from openpyxl import load_workbook

    def node_sum(pid):
        return d2(q1(DB, 'SELECT SUM(due_amount) FROM payment_nodes WHERE project_id=?', (pid,)) or 0)

    def due_of(pid, nt):
        return _node_vals(node_ids(pid, nt)[0])['due']

    def sql_exec(sql, args=()):
        conn = sqlite3.connect(DB)
        conn.execute(sql, args)
        conn.commit()
        conn.close()

    def excel_header(resp, keys):
        """返回 xlsx 中含 keys 的 sheet 的第一行表头（按子串匹配）。"""
        wb = load_workbook(_io.BytesIO(resp.content))
        for ws in wb.worksheets:
            rows = list(ws.iter_rows(values_only=True))
            for row in rows[:3]:
                vals = [str(c) if c is not None else '' for c in row]
                if all(any(k in v for v in vals) for k in keys):
                    return vals
        return []

    # ---------- ① 仅申请未付款的节点也冻结（due/status/applied/paid 不动、不承接差额） ----------
    _, p1 = create_project(s_admin, 'QA-CR06-APPLY', 'QA仅申请冻结', [('合同价款', '100000', '0')])
    if p1:
        iid1 = item_ids(p1)[0]
        nf1 = node_ids(p1, 'first')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % nf1,
               {'action': 'apply', 'apply_amount': '30000', 'apply_no': C.next_apply_no('QA-CR06-A')})
        frozen_before = _node_vals(nf1)
        r1, r2 = contract_change(s_admin, p1, {iid1: '110000'})
        frozen_after = _node_vals(nf1)
        check('CR06', '仅申请未付款的节点在合同变更时冻结（due/status/applied/paid 全不变）',
              r2 is not None and r2.status_code == 302 and frozen_after == frozen_before,
              'r2=%s before=%s after=%s' % (getattr(r2, 'status_code', None), frozen_before, frozen_after))
        spread = {nt: due_of(p1, nt) for nt in ('progress', 'acceptance', 'warranty')}
        expected = {'progress': d2('59428.57'), 'acceptance': d2('17142.86'), 'warranty': d2('3428.57')}
        check('CR06', '仅申请冻结：差额 80,000 只分给未冻结节点（按原应付比例）',
              all(abs(spread[nt] - expected[nt]) < 0.02 for nt in expected)
              and abs(sum(spread.values()) - 80000) < 0.01,
              '实际=%s 期望≈%s' % (spread, expected))
        check('CR06', '仅申请冻结：节点应付合计=新总额 110,000（守恒）',
              abs(node_sum(p1) - 110000) < 0.01, '合计=%.2f' % node_sum(p1))

    # ---------- ② 仅开票的节点也冻结 ----------
    _, p2 = create_project(s_admin, 'QA-CR06-INV', 'QA仅开票冻结', [('合同价款', '10000', '0')])
    if p2:
        iid2, np2 = item_ids(p2)[0], node_ids(p2, 'progress')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % np2,
               {'action': 'invoice', 'invoice_amount': '2000', 'invoice_no': C.next_apply_no('QA-CR06-FP')})
        inv_before = _node_vals(np2)
        r1, r2 = contract_change(s_admin, p2, {iid2: '12000'})
        inv_after = _node_vals(np2)
        check('CR06', '仅开票的节点在合同变更时冻结（应付/开票额/状态不变）',
              r2 is not None and r2.status_code == 302 and inv_after == inv_before,
              'r2=%s before=%s after=%s' % (getattr(r2, 'status_code', None), inv_before, inv_after))
        check('CR06', '仅开票冻结：节点合计=12,000 且冻结节点未承接差额',
              abs(node_sum(p2) - 12000) < 0.01 and abs(inv_after['due'] - inv_before['due']) < 0.005,
              '合计=%.2f 冻结应付=%.2f' % (node_sum(p2), inv_after['due']))

    # ---------- ③ 全部节点已冻结：变更总额≠冻结应付合计时阻断 ----------
    _, p3 = create_project(s_admin, 'QA-CR06-ALL', 'QA全冻结阻断', [('合同价款', '10000', '0')])
    if p3:
        iid3 = item_ids(p3)[0]
        for nt, data in (('first', {'action': 'apply', 'apply_amount': '100',
                                    'apply_no': C.next_apply_no('QA-CR06-F')}),
                         ('progress', {'action': 'invoice', 'invoice_amount': '100',
                                       'invoice_no': C.next_apply_no('QA-CR06-I')}),
                         ('acceptance', {'action': 'pay', 'paid_amount': '100',
                                         'pay_date': '2026-10-28'}),
                         ('warranty', {'action': 'apply', 'apply_amount': '100',
                                       'apply_no': C.next_apply_no('QA-CR06-W')})):
            C.post(s_admin, BASE, '/nodes/%d/update' % node_ids(p3, nt)[0], data)
        sum_before3 = node_sum(p3)
        r1, r2 = contract_change(s_admin, p3, {iid3: '20000'})
        check('CR06', '全部节点已冻结时，变更总额≠冻结应付合计被阻断（库不变）',
              r2 is None and abs(node_sum(p3) - sum_before3) < 0.005,
              'r2=%s 合计=%.2f' % (getattr(r2, 'status_code', None), node_sum(p3)))

    # ---------- ④ 新总额 < 冻结应付合计（仅申请冻结也算） ----------
    _, p4 = create_project(s_admin, 'QA-CR06-LOW', 'QA低于冻结额', [('合同价款', '100000', '0')])
    if p4:
        iid4, nf4 = item_ids(p4)[0], node_ids(p4, 'first')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % nf4,
               {'action': 'apply', 'apply_amount': '30000', 'apply_no': C.next_apply_no('QA-CR06-L')})
        sum_before4 = node_sum(p4)
        r1, r2 = contract_change(s_admin, p4, {iid4: '20000'})
        check('CR06', '新总额小于冻结节点应付合计时阻断（库不变）',
              r2 is None and abs(node_sum(p4) - sum_before4) < 0.005,
              'r2=%s 合计=%.2f' % (getattr(r2, 'status_code', None), node_sum(p4)))

    # ---------- ⑤ 设计 §2.3 数字例子：100 万 → 110 万 ----------
    _, p5 = create_project(s_admin, 'QA-CR06-1100K', 'QA一百万变更', [('合同价款', '1000000', '0')])
    if p5:
        iid5, nf5 = item_ids(p5)[0], node_ids(p5, 'first')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % nf5,
               {'action': 'apply', 'apply_amount': '300000', 'apply_no': C.next_apply_no('QA-CR06-11A')})
        C.post(s_admin, BASE, '/nodes/%d/update' % nf5,
               {'action': 'pay', 'paid_amount': '300000', 'pay_date': '2026-10-28'})
        r1, r2 = contract_change(s_admin, p5, {iid5: '1100000'})
        got = {nt: due_of(p5, nt) for nt in ('first', 'progress', 'acceptance', 'warranty')}
        exp = {'first': d2('300000'), 'progress': d2('594285.71'),
               'acceptance': d2('171428.57'), 'warranty': d2('34285.72')}
        check('CR06', '110 万例子：冻结 300,000、分摊 594,285.71/171,428.57/34,285.72（尾差归质保）',
              r2 is not None and all(abs(got[k] - exp[k]) < 0.02 for k in exp)
              and abs(node_sum(p5) - 1100000) < 0.01,
              '实际=%s 期望=%s 合计=%.2f' % (got, exp, node_sum(p5)))
        chg = [x for x in _audit_rows(0) if 'contract_change' in str(x.get('action', ''))
               and str(x.get('object_id')) == str(p5)]
        check('CR06', '110 万例子：变更写 project.contract_change 审计（含 before/after）',
              bool(chg), '审计行=%d' % len(chg))

    # ---------- ⑥ 详情页：未付/未申请列 + 冻结标签 + 两类红标 ----------
    _, p6 = create_project(s_admin, 'QA-CR06-PAGE', 'QA口径页面', [('合同价款', '100000', '0')])
    if p6:
        nf6 = node_ids(p6, 'first')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % nf6,
               {'action': 'apply', 'apply_amount': '30000', 'apply_no': C.next_apply_no('QA-CR06-P')})
        page6 = s_admin.get(BASE + '/projects/%d' % p6, timeout=60).text
        check('CR06', '详情主表含「未付」「未申请」列',
              '未付' in page6 and '未申请' in page6, '页面缺列')
        check('CR06', '仅申请节点在详情页标「已冻结」',
              '已冻结' in page6, '页面无冻结标签')
        # 直接改库模拟历史异常数据：paid>applied（超付申请）、applied>due（超额申请）
        sql_exec('UPDATE payment_nodes SET applied_amount=?, paid_amount=? WHERE id=?',
                 ('320000', '340000', node_ids(p6, 'progress')[0]))
        page6b = s_admin.get(BASE + '/projects/%d' % p6, timeout=60).text
        check('CR06', '详情页显示「超付申请」红标（paid>applied）', '超付申请' in page6b,
              '未出现超付申请标记')
        check('CR06', '详情页显示「超额申请」红标（applied>due）', '超额申请' in page6b,
              '未出现超额申请标记')

    # ---------- ⑦ 报表：列名「超应付金额」、异常备注、未申请、提醒口径 ----------
    _, prem = create_project(s_admin, 'QA-CR06-REM', 'QA提醒项目', [('QA-CR06提醒科目', '10000', '0')])
    _, pfull = create_project(s_admin, 'QA-CR06-FULL', 'QA已付清项目', [('QA-CR06付清科目', '10000', '0')])
    if prem and pfull:
        n_rem = node_ids(prem, 'first')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % n_rem,
               {'action': 'apply', 'apply_amount': '3000', 'apply_no': C.next_apply_no('QA-CR06-R1')})
        C.post(s_admin, BASE, '/nodes/%d/update' % n_rem,
               {'action': 'pay', 'paid_amount': '1000', 'pay_date': '2026-10-28'})
        n_full = node_ids(pfull, 'first')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % n_full,
               {'action': 'apply', 'apply_amount': '3000', 'apply_no': C.next_apply_no('QA-CR06-R2')})
        C.post(s_admin, BASE, '/nodes/%d/update' % n_full,
               {'action': 'pay', 'paid_amount': '3000', 'pay_date': '2026-10-28'})
        rep = s_admin.get(BASE + '/reports', timeout=60).text
        check('CR06', '报表列含「超应付金额」「未付异常备注」「未申请」',
              all(k in rep for k in ('超应付金额', '未付异常备注', '未申请')), '报表缺列')
        block = rep.split('待办提醒', 1)[-1].split('付款台账总览', 1)[0]
        check('CR06', '提醒按真实欠付（applied-paid>0）：部分付款项目在提醒中',
              'QA-CR06提醒科目' in block, '提醒块未包含部分付款节点')
        check('CR06', '提醒不含已付清项目（applied-paid=0）',
              'QA-CR06付清科目' not in block, '提醒块错误包含已付清节点')

    # ---------- ⑧ 导出：列顺序/异常备注/合计，两处导出口径一致 ----------
    _, p8 = create_project(s_admin, 'QA-CR06-EXP', 'QA导出项目', [('QA-CR06导出科目', '30000', '0')])
    if p8:
        n8 = node_ids(p8, 'first')[0]
        sql_exec('UPDATE payment_nodes SET applied_amount=?, paid_amount=? WHERE id=?',
                 ('32000', '34000', n8))
        resp8 = s_admin.get(BASE + '/projects/%d/export.xlsx' % p8, timeout=60)
        hdr8 = []
        note8 = ''
        try:
            wb8 = load_workbook(_io.BytesIO(resp8.content))
            for ws in wb8.worksheets:
                rows8 = list(ws.iter_rows(values_only=True))
                if not rows8:
                    continue
                if any('未付金额' in str(c) for c in rows8[0] if c is not None):
                    hdr8 = [str(c) for c in rows8[0]]
                    idx_note = hdr8.index('未付异常备注') if '未付异常备注' in hdr8 else None
                    if idx_note is not None:
                        for row in rows8[1:]:
                            if any('QA-CR06导出科目' in str(c) for c in row if c is not None):
                                note8 = str(row[idx_note] or '')
                                break
                    break
        except Exception as e:
            check('CR06', '项目导出 xlsx 可解析', False,
                  'status=%s %r' % (resp8.status_code, e))
        need8 = ['应付金额', '已申请金额', '已开票金额', '已支付金额', '未付金额',
                 '未申请金额', '未付异常备注', '付款状态', '发票状态']
        check('CR06', '项目导出表头含新列（未付/未申请/未付异常备注/付款状态/发票状态）',
              all(k in hdr8 for k in need8), '表头=%s' % (hdr8,))
        check('CR06', '项目导出「未付异常备注」同时写超付申请与超额申请',
              '超付申请' in note8 and '超额申请' in note8, '备注=%r' % note8)
        order_ok = all(k in hdr8 for k in ('未付金额', '未申请金额', '未付异常备注', '状态'))
        if order_ok:
            order_ok = (hdr8.index('未付金额') < hdr8.index('未申请金额')
                        < hdr8.index('未付异常备注') < hdr8.index('状态'))
        check('CR06', '项目导出节点顺序：未付金额 → 未申请金额 → 未付异常备注 → 状态',
              order_ok, '表头=%s' % (hdr8,))

        resp_rep = s_admin.get(BASE + '/reports/export.xlsx', timeout=60)
        hdr_rep = excel_header(resp_rep, ['项目名称', '未付']) if resp_rep.status_code == 200 else []
        check('CR06', '报表导出表头含「未申请金额」「未付异常备注」「超应付金额」',
              all(any(k in v for v in hdr_rep) for k in ('未申请金额', '未付异常备注', '超应付金额')),
              'status=%s 表头=%s' % (resp_rep.status_code, hdr_rep))

        # scripts/export_excel.py 与 app/exporter.py 的列名/口径必须一致
        tmpd = tempfile.mkdtemp(prefix='qa_cr06_exp_')
        try:
            dbcopy = os.path.join(tmpd, 'copy.db')
            _shutil.copyfile(DB, dbcopy)
            outdir = os.path.join(tmpd, 'out')
            os.makedirs(outdir, exist_ok=True)
            env = os.environ.copy()
            env['PYTHONIOENCODING'] = 'utf-8'
            env['PYTHONUTF8'] = '1'
            proc = subprocess.run(
                [sys.executable, os.path.join(PROJECT_ROOT, 'scripts', 'export_excel.py'),
                 '--db', dbcopy, '--out', outdir, '--no-audit'],
                cwd=PROJECT_ROOT, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=180, env=env)
            script_hdr = []
            for name in sorted(os.listdir(outdir)):
                if not name.lower().endswith('.xlsx'):
                    continue
                wb2 = load_workbook(os.path.join(outdir, name))
                for ws2 in wb2.worksheets:
                    first = next(ws2.iter_rows(values_only=True), None)
                    cells = [str(c) for c in first if c is not None] if first else []
                    # 项目明细 sheet 的节点表头以「科目/节点/应付金额」开头；
                    # 报表汇总 sheet 只有「应付金额」没有「节点」列，需跳过。
                    if '科目' in cells and '节点' in cells and '未付金额' in cells:
                        script_hdr = cells
                        break
                if script_hdr:
                    break
            from app.exporter import NODE_HEADERS as _NH
            check('CR06', 'scripts/export_excel.py 导出成功且节点表头与 app/exporter 一致',
                  proc.returncode == 0 and list(script_hdr) == list(_NH),
                  'rc=%s 脚本表头=%s app=%s err=%s' % (
                      proc.returncode, script_hdr, list(_NH), (proc.stderr or '')[-200:]))
        finally:
            _shutil.rmtree(tmpd, ignore_errors=True)

    # ---------- ⑨ 无迁移：派生值全部即时计算，不新增列/不回写 ----------
    cols = {row[1] for row in q(DB, 'PRAGMA table_info(payment_nodes)')}
    check('CR06', '旧库不迁移：payment_nodes 不新增未付/未申请列（纯派生）',
          not ({'unpaid_amount', 'unapplied_amount'} & cols), '多出列=%s' % (
              {'unpaid_amount', 'unapplied_amount'} & cols))
    check('CR06', '旧库不迁移：历史 applied/paid 数据仍按新公式即时展示（详情页不报错）',
          p6 is not None and s_admin.get(BASE + '/projects/%d' % p6, timeout=60).status_code == 200)


_C06_TAG_RE = re.compile(r'<[^>]+>')


def _c06_text(fragment):
    return re.sub(r'\s+', ' ', _C06_TAG_RE.sub(' ', fragment)).strip()


def _c06_tables(html):
    """按 <table> 切分，返回 [(headers, [(cells, attrs), ...]), ...]。"""
    out = []
    for tbl in re.findall(r'<table\b.*?</table>', html, re.S):
        trs = re.findall(r'<tr\b.*?</tr>', tbl, re.S)
        if not trs:
            continue
        hdr_cells = re.findall(r'<(th|td)\b([^>]*)>(.*?)</\1>', trs[0], re.S)
        headers = [_c06_text(c[2]) for c in hdr_cells]
        rows = []
        for tr in trs[1:]:
            cells = re.findall(r'<(td|th)\b([^>]*)>(.*?)</\1>', tr, re.S)
            if not cells:
                continue
            rows.append(([_c06_text(c[2]) for c in cells], [c[1] for c in cells]))
        out.append((headers, rows))
    return out


def _cr06_review_cases(s_admin):
    """CR-06 评审修正验收：冻结文案统一 / 未付异常归位 / 详情 N+1 消除。"""
    # ---------- ⑴ 运行时文案：app/ 与 scripts/ 不再出现旧说法 ----------
    runtime_files = []
    for sub in ('app', 'scripts'):
        for root, _dirs, files in os.walk(os.path.join(PROJECT_ROOT, sub)):
            for fn in files:
                if fn.endswith(('.py', '.html')):
                    runtime_files.append(os.path.join(root, fn))
    legacy = []
    for fp in runtime_files:
        try:
            with open(fp, encoding='utf-8', errors='replace') as fh:
                text = fh.read()
        except OSError:
            continue
        rel = os.path.relpath(fp, PROJECT_ROOT)
        for bad in ('已付款节点', '已付节点'):
            if bad in text:
                legacy.append('%s:%s' % (rel, bad))
    check('CR06评审', '运行时文案（app/、scripts/）无「已付款节点/已付节点」旧说法',
          not legacy, '命中=%s' % (legacy[:5],))

    tpl = os.path.join(PROJECT_ROOT, 'app', 'templates')
    with open(os.path.join(tpl, 'contract_change.html'), encoding='utf-8') as fh:
        cc_html = fh.read()
    with open(os.path.join(tpl, 'project_detail.html'), encoding='utf-8') as fh:
        pd_html = fh.read()
    with open(os.path.join(tpl, 'project_form.html'), encoding='utf-8') as fh:
        pf_html = fh.read()
    with open(os.path.join(PROJECT_ROOT, 'app', 'routes.py'), encoding='utf-8') as fh:
        rt_src = fh.read()
    check('CR06评审', '冻结文案统一为「已发生业务节点」（变更页两处 + 变更 flash）',
          cc_html.count('已发生业务节点') >= 2 and '已发生业务节点冻结未改' in rt_src,
          '变更页=%d flash=%s' % (cc_html.count('已发生业务节点'),
                                  '已发生业务节点冻结未改' in rt_src))
    # CR-07 ③ 后按架构师口径：新建时项目还没有业务数据，冻结/锁定提示只放在
    # 详情页与变更页；新建页不应出现冻结/锁定文案（否则干扰新建用户）。
    check('CR06评审', '冻结口径只在详情页/变更页，新建页不出现冻结/锁定提示',
          '已发生任一业务' in pd_html and ('冻结' not in pf_html and '锁定' not in pf_html),
          '详情页=%s 新建页冻结=%s/锁定=%s' % ('已发生任一业务' in pd_html,
                                              '冻结' in pf_html, '锁定' in pf_html))

    # ---------- ⑵ 未付格：异常备注同格标红，状态列不再承载备注 ----------
    def sql_exec(sql, args=()):
        conn = sqlite3.connect(DB)
        try:
            conn.execute(sql, args)
            conn.commit()
        finally:
            conn.close()

    create_project(s_admin, 'QA-CR06-REV1M', 'CR06评审未付格', [('评审科目', '1000000')])
    pid = q1(DB, "SELECT id FROM projects WHERE project_no='QA-CR06-REV1M'")
    n_first = q1(DB, "SELECT id FROM payment_nodes WHERE project_id=? AND node_type='first'", (pid,))
    n_prog = q1(DB, "SELECT id FROM payment_nodes WHERE project_id=? AND node_type='progress'", (pid,))
    sql_exec("UPDATE payment_nodes SET applied_amount=320000, paid_amount=340000, status='已付款' WHERE id=?", (n_first,))
    sql_exec('UPDATE payment_nodes SET applied_amount=100 WHERE id=?', (n_prog,))
    page = s_admin.get(BASE + '/projects/%d' % pid, timeout=60)
    html = page.text

    headers, rows = [], []
    node_tables = []
    for hdr, rws in _c06_tables(html):
        if '未付' in hdr and '未申请' in hdr:
            node_tables.append((hdr, rws))
            if not headers:
                headers, rows = hdr, rws
    check('CR06评审', '详情页节点表存在未付列且表头改为「状态/异常」（不再叫「进度」）',
          bool(headers) and '未付' in headers and '状态/异常' in headers and '进度' not in headers,
          'headers=%s' % (headers,))

    def row_of(amount_text):
        """跨节点类型分组的所有表找金额所在行，返回 (headers, texts, attrs)。"""
        for hdr, rws in node_tables:
            for texts, attrs in rws:
                if any(amount_text in t for t in texts):
                    return hdr, texts, attrs
        return None, None, None

    h_bad, t_bad, a_bad = row_of('300,000.00')
    i_unpaid = h_bad.index('未付') if h_bad and '未付' in h_bad else -1
    i_state = h_bad.index('状态/异常') if h_bad and '状态/异常' in h_bad else -1
    bad_unpaid = t_bad[i_unpaid] if t_bad and i_unpaid >= 0 else ''
    bad_state = t_bad[i_state] if t_bad and i_state >= 0 else ''
    bad_cls = a_bad[i_unpaid] if a_bad and i_unpaid >= 0 else ''
    check('CR06评审', '未付为 0 但存在超付申请/超额申请时，备注落在未付格内',
          '超付申请' in bad_unpaid and '超额申请' in bad_unpaid and '20,000.00' in bad_unpaid,
          '未付格=%s' % bad_unpaid)
    check('CR06评审', '未付为 0 且有异常时未付格标红（text-danger）',
          'text-danger' in bad_cls and bad_unpaid.startswith('￥0.00'),
          '未付格=%r class=%r' % (bad_unpaid, bad_cls))
    check('CR06评审', '状态/异常列不再承载未付异常备注（备注只在未付格）',
          '超付申请' not in bad_state and '超额申请' not in bad_state,
          '状态格=%s' % bad_state)

    h_ok, t_ok, _a_ok = row_of('520,000.00')
    i_ok = h_ok.index('未付') if h_ok and '未付' in h_ok else -1
    ok_unpaid = t_ok[i_ok] if t_ok and i_ok >= 0 else ''
    check('CR06评审', '正常未付（未付>0）格显示金额且不带异常备注',
          '100.00' in ok_unpaid and '超付申请' not in ok_unpaid and '超额申请' not in ok_unpaid,
          '未付格=%s' % ok_unpaid)

    # ---------- ⑶ 查询次数：详情页不随节点数线性增长；报表无逐节点 N+1 ----------
    from sqlalchemy import event as _sa_event
    from sqlalchemy.engine import Engine as _Engine

    def count_queries(fn):
        counter = {'n': 0}

        def _rec(*_a, **_k):
            counter['n'] += 1

        _sa_event.listen(_Engine, 'before_cursor_execute', _rec)
        try:
            resp = fn()
        finally:
            _sa_event.remove(_Engine, 'before_cursor_execute', _rec)
        return counter['n'], resp

    create_project(s_admin, 'QA-CR06-REV12', 'CR06评审12节点', [('甲', '10000'), ('乙', '20000'), ('丙', '30000')])
    create_project(s_admin, 'QA-CR06-REV4', 'CR06评审4节点', [('丁', '10000')])
    pid12 = q1(DB, "SELECT id FROM projects WHERE project_no='QA-CR06-REV12'")
    pid4 = q1(DB, "SELECT id FROM projects WHERE project_no='QA-CR06-REV4'")
    q12, r12 = count_queries(lambda: s_admin.get(BASE + '/projects/%d' % pid12, timeout=60))
    q4, r4 = count_queries(lambda: s_admin.get(BASE + '/projects/%d' % pid4, timeout=60))
    check('CR06评审', '详情页查询数不随节点数线性增长（12 节点 vs 4 节点 SQL 差 ≤ 3）',
          r12.status_code == 200 and r4.status_code == 200 and (q12 - q4) <= 3,
          'q12=%d q4=%d delta=%d' % (q12, q4, q12 - q4))
    qrep, rrep = count_queries(lambda: s_admin.get(BASE + '/reports', timeout=120))
    check('CR06评审', '报表页无逐节点 N+1（整库渲染 SQL < 30 条）',
          rrep.status_code == 200 and qrep < 30, 'q=%d status=%s' % (qrep, rrep.status_code))


#: 付款节点管理里每组（node-section）的组名与 <tbody> 内容
NODE_SECTION_RE = re.compile(
    r'<div class="node-head">.*?<span class="t">([^<]*)</span>.*?<tbody>(.*?)</tbody>', re.S)
ROW_FIRST_CELL_RE = re.compile(r'<tr>\s*<td>(.*?)</td>', re.S)


def _detail_node_sections(sess, pid):
    """解析详情页「付款节点管理」：返回 [(组名, [每行首列纯文本])]。"""
    html = sess.get(BASE + '/projects/%d' % pid, timeout=60).text
    out = []
    for title, body in NODE_SECTION_RE.findall(html):
        cells = []
        for raw in ROW_FIRST_CELL_RE.findall(body):
            text = re.sub(r'<[^>]+>', ' ', raw)
            text = re.sub(r'\s+', ' ', text).strip()
            cells.append(text)
        out.append((title.strip(), cells))
    return html, out


def _cell_name_stats(cells, names):
    """按科目名归类每行首列文本：详情页按节点类型分组，行序与库序不同。

    返回 ``(是否每行恰好命中且数量吻合, 统计 Counter, 未命中明细)``。
    """
    stat = Counter()
    bad = []
    uniq = sorted(set(names))
    for c in cells:
        found = [nm for nm in uniq if nm in c]
        if len(found) == 1:
            stat[found[0]] += 1
        else:
            bad.append((c, found))
    ok = (not bad and stat == Counter(names) and all(c.strip() for c in cells))
    return ok, stat, bad


NODE_TYPE_LABEL_ORDER = [('first', '首付款'), ('progress', '进度款'),
                         ('acceptance', '验收款'), ('warranty', '质保金')]


def _detail_grouped_check(sess, pid):
    """按架构师口径校验详情页节点表：类型分组顺序 + 组内按科目顺序。

    页面按节点类型渲染多张表（组内按科目顺序），不做 flatten 后与库序比较。
    返回 ``(问题列表, 分组解析结果)``，空问题列表即通过。
    """
    _, sections = _detail_node_sections(sess, pid)
    active = q(DB, 'SELECT n.node_type, i.item_name FROM payment_nodes n '
                   'JOIN project_items i ON i.id = n.item_id '
                   'WHERE n.project_id=? AND n.ratio > 0 ORDER BY n.id', (pid,))
    expect_types = [t for t, _label in NODE_TYPE_LABEL_ORDER
                    if any(r[0] == t for r in active)]
    label_of = dict(NODE_TYPE_LABEL_ORDER)
    problems = []
    if len(sections) != len(expect_types):
        problems.append('分组数 %d != 期望 %d' % (len(sections), len(expect_types)))
    for idx, (title, cells) in enumerate(sections):
        if idx >= len(expect_types):
            break
        nt = expect_types[idx]
        if not title.startswith(label_of[nt]):
            problems.append('第%d组标题 %r 应为 %s' % (idx + 1, title, label_of[nt]))
        expect_names = [r[1] for r in active if r[0] == nt]
        if len(cells) != len(expect_names):
            problems.append('%s 行数 %d != %d' % (nt, len(cells), len(expect_names)))
        for k, (cell, name) in enumerate(zip(cells, expect_names)):
            if not cell.strip() or name not in cell:
                problems.append('%s 第%d行 %r 应含 %r' % (nt, k + 1, cell, name))
    return problems, sections


def _cr07_3_cases(s_admin):
    """CR-07 ③：付款节点管理「科目」列显示为空（模板用了不存在的 n.item_name）。"""
    # 1) 种子项目（3 科目 × 4 类型）：类型分组顺序 + 组内科目顺序，首列非空不串行
    probs1, sections1 = _detail_grouped_check(s_admin, 1)
    check('CR07③科目列', '种子项目节点表每行首列 = 对应科目名（不再空白）',
          not probs1 and sum(len(cs) for _t, cs in sections1) > 0,
          'probs=%s 首列样例=%s' % (probs1[:3], [cs[:2] for _t, cs in sections1][:4]))
    check('CR07③科目列', '种子项目按类型分组、组内按科目顺序展示',
          not probs1 and len(sections1) >= 2,
          'groups=%s' % [t for t, _cs in sections1])

    # 2) 多科目项目：每行显示自己的科目名，不串到别的科目
    _, pid2 = create_project(s_admin, 'QA-CR07-COL2', 'QA科目列多科目',
                             [('QA甲科目', '10000', '0'), ('QA乙科目', '20000', '0')])
    if pid2:
        probs2, sections2 = _detail_grouped_check(s_admin, pid2)
        names2 = set()
        for _t, cs in sections2:
            for c in cs:
                hit = [nm for nm in ('QA甲科目', 'QA乙科目') if nm in c]
                names2.update(hit)
        check('CR07③科目列', '多科目项目逐行匹配、科目名不串行',
              not probs2 and names2 == {'QA甲科目', 'QA乙科目'},
              'probs=%s 命中=%s' % (probs2[:3], sorted(names2)))

    # 3) 识别生成的「合同价款」项目：节点表显示「合同价款」
    _, pid3 = create_project(s_admin, 'QA-CR07-COL3', 'QA合同价款科目',
                             [('合同价款', '165000', '0')])
    if pid3:
        probs3, sections3 = _detail_grouped_check(s_admin, pid3)
        all_cells3 = [c for _t, cs in sections3 for c in cs]
        check('CR07③科目列', '「合同价款」项目节点表显示合同价款',
              not probs3 and bool(all_cells3) and all('合同价款' in c for c in all_cells3),
              'probs=%s cells=%s' % (probs3[:2], all_cells3[:4]))

    # 4) 异常数据：节点 item 关联为空 → 显示「—」、页面不 500（手工制造脏数据）
    if pid2:
        nid = q1(DB, 'SELECT id FROM payment_nodes WHERE project_id=? ORDER BY id LIMIT 1', (pid2,))
        old_item = q1(DB, 'SELECT item_id FROM payment_nodes WHERE id=?', (nid,))
        conn = sqlite3.connect(DB, timeout=15)
        try:
            conn.execute('UPDATE payment_nodes SET item_id=999999 WHERE id=?', (nid,))
            conn.commit()
        finally:
            conn.close()
        resp, sections4 = _detail_node_sections(s_admin, pid2)
        cells4 = [c for _t, cs in sections4 for c in cs]
        conn = sqlite3.connect(DB, timeout=15)
        try:  # 还原脏数据，避免影响后续导出/报表用例
            conn.execute('UPDATE payment_nodes SET item_id=? WHERE id=?', (old_item, nid))
            conn.commit()
        finally:
            conn.close()
        check('CR07③科目列', 'item 关联为空时显示「—」且页面不 500',
              '付款节点管理' in resp and '—' in cells4,
              'cells=%s' % cells4[:6])

    # 5) 未勾选的节点类型不出现空分组、不建节点（CR-07 ② 的详情侧口径）
    _, pid5 = create_project(s_admin, 'QA-CR07-TYPES2', 'QA仅两类节点',
                             [('科目', '10000', '0')],
                             ratios={'node_types': ['first', 'progress'],
                                     'ratio_first': '40', 'ratio_progress': '60'})
    if pid5:
        probs5, sections5 = _detail_grouped_check(s_admin, pid5)
        n_db5 = q1(DB, 'SELECT COUNT(*) FROM payment_nodes WHERE project_id=?', (pid5,))
        check('CR07③科目列', '只勾选两类节点时详情页只有两个分组、无空分组',
              not probs5 and len(sections5) == 2 and n_db5 == 2,
              'groups=%s db_nodes=%s probs=%s' % ([t for t, _cs in sections5], n_db5, probs5[:2]))


def _cr07_2_cases(s_admin):
    """CR-07 ②：新建/加科目改为勾选式付款节点（未勾选即不存在、不展示）。"""

    def post_new(no, name, node_types, ratios):
        data = {'project_no': no, 'name': name, 'item_name': ['科目甲'],
                'tax_rate': ['6%'], 'original_amount': ['10000']}
        if node_types is not None:
            data['node_types'] = list(node_types)
        for k, v in (ratios or {}).items():
            data['ratio_' + k] = v
        return C.post(s_admin, BASE, '/projects/new', data)

    def new_pid(r):
        loc = r.headers.get('Location', '')
        return int(loc.rstrip('/').split('/')[-1]) if r.status_code == 302 and '/projects/' in loc else None

    # 1) 只勾 1 类（首付 100%）：库与详情只有 1 个节点 / 1 个分组
    r1 = post_new('QA-CR07-N1', 'QA单节点项目', ['first'], {'first': '100'})
    pid1 = new_pid(r1)
    if pid1:
        types1 = [x[0] for x in q(DB, 'SELECT node_type FROM payment_nodes WHERE project_id=? ORDER BY id', (pid1,))]
        probs1, sections1 = _detail_grouped_check(s_admin, pid1)
        due1 = d2(q1(DB, 'SELECT SUM(due_amount) FROM payment_nodes WHERE project_id=?', (pid1,)) or 0)
        check('CR07②勾选节点', '只勾 1 类时只建 1 个节点且详情仅 1 组 1 行',
              types1 == ['first'] and not probs1 and len(sections1) == 1
              and len(sections1[0][1]) == 1 and due1 == d2('10000'),
              'types=%s groups=%s probs=%s due=%s' % (types1, [t for t, _c in sections1], probs1[:2], due1))
    else:
        check('CR07②勾选节点', '只勾 1 类时只建 1 个节点且详情仅 1 组 1 行', False,
              'code=%s 未建项目' % r1.status_code)

    # 2) 勾 3 类（40/50/10）：只建 3 个节点、金额按比例
    r2 = post_new('QA-CR07-N3', 'QA三类节点', ['first', 'progress', 'acceptance'],
                  {'first': '40', 'progress': '50', 'acceptance': '10'})
    pid2b = new_pid(r2)
    if pid2b:
        rows2 = q(DB, 'SELECT node_type, due_amount FROM payment_nodes WHERE project_id=? ORDER BY id', (pid2b,))
        dues2 = {t: d2(v) for t, v in rows2}
        probs2, sections2 = _detail_grouped_check(s_admin, pid2b)
        check('CR07②勾选节点', '勾 3 类时只建 3 个节点且金额按勾选比例',
              len(rows2) == 3 and set(dues2) == {'first', 'progress', 'acceptance'}
              and dues2['first'] == d2('4000') and dues2['progress'] == d2('5000')
              and dues2['acceptance'] == d2('1000') and not probs2,
              'rows=%s probs=%s' % (rows2, probs2[:2]))
        check('CR07②勾选节点', '未勾选的质保金不建节点、详情表无该分组',
              'warranty' not in dues2 and not any(t.startswith('质保金') for t, _c in sections2),
              'groups=%s' % [t for t, _c in sections2])
    else:
        check('CR07②勾选节点', '勾 3 类时只建 3 个节点且金额按勾选比例', False,
              'code=%s 未建项目' % r2.status_code)
        check('CR07②勾选节点', '未勾选的质保金不建节点、详情表无该分组', False, '依赖上一条')

    # 3) 0 勾选：拒绝且不建项目
    r3 = post_new('QA-CR07-N0', 'QA零勾选', [], None)
    check('CR07②勾选节点', '一个都不勾选时拒绝新建（提示至少勾选一类）',
          r3.status_code == 200 and '至少勾选' in r3.text
          and not q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-CR07-N0',)),
          'code=%s 提示=%s' % (r3.status_code, '至少勾选' in r3.text))

    # 4) 只勾非法类型：等价 0 勾选，拒绝
    r4 = post_new('QA-CR07-NX', 'QA非法类型', ['bogus'], None)
    check('CR07②勾选节点', '只传非法节点类型时拒绝（按未勾选处理）',
          r4.status_code == 200 and not q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-CR07-NX',)),
          'code=%s' % r4.status_code)

    # 5) 勾选类型比例合计 != 100：拒绝
    r5 = post_new('QA-CR07-N90', 'QA比例90', ['first', 'progress'],
                  {'first': '40', 'progress': '50'})
    check('CR07②勾选节点', '勾选类型比例合计 90% 时拒绝新建',
          r5.status_code == 200 and not q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-CR07-N90',)),
          'code=%s' % r5.status_code)

    # 6) 勾选但该类型比例为 0：拒绝
    r6 = post_new('QA-CR07-NZ', 'QA零比例', ['first', 'progress'],
                  {'first': '0', 'progress': '100'})
    check('CR07②勾选节点', '勾选类型比例为 0 时拒绝新建',
          r6.status_code == 200 and not q1(DB, 'SELECT id FROM projects WHERE project_no=?', ('QA-CR07-NZ',)),
          'code=%s' % r6.status_code)

    # 7) 加科目不新增节点类型：节点数翻倍、类型集合不变
    if pid1:
        before = q1(DB, 'SELECT COUNT(*) FROM payment_nodes WHERE project_id=?', (pid1,))
        item_data = {'item_name': 'QA追加科目', 'tax_rate': '6%', 'original_amount': '5000',
                     'ratio_first': '100'}
        C.post(s_admin, BASE, '/projects/%d/items' % pid1, item_data)
        after = q1(DB, 'SELECT COUNT(*) FROM payment_nodes WHERE project_id=?', (pid1,))
        types_after = sorted(set(x[0] for x in q(DB, 'SELECT node_type FROM payment_nodes WHERE project_id=?', (pid1,))))
        check('CR07②勾选节点', '加科目沿用项目已有节点类型、不新增未勾选类型',
              after == before * 2 and types_after == ['first'],
              'before=%s after=%s types=%s' % (before, after, types_after))

    # 8) 导出只包含存在的节点（3 类项目：节点行只 3 个、无质保金）
    if pid2b:
        resp = s_admin.get(BASE + '/projects/%d/export.xlsx' % pid2b, timeout=120)
        node_rows = 0
        has_warranty = False
        bad = ''
        try:
            from io import BytesIO
            from openpyxl import load_workbook
            wb = load_workbook(BytesIO(resp.content))
            for ws in wb.worksheets:
                for row in ws.iter_rows(values_only=True):
                    line = ' '.join(str(c) if c is not None else '' for c in row)
                    if any(k in line for k in ('首付款', '进度款', '验收款', '质保金')):
                        node_rows += 1
                        if '质保金' in line:
                            has_warranty = True
            ok8 = resp.status_code == 200 and node_rows == 3 and not has_warranty
        except Exception as exc:  # 解析失败按失败上报
            ok8 = False
            bad = repr(exc)
        check('CR07②勾选节点', '项目导出 xlsx 只含存在的 3 个节点、无质保金行',
              ok8, 'code=%s rows=%s warranty=%s %s' % (resp.status_code, node_rows, has_warranty, bad))



def _cr07_4_cases(s_admin):
    """CR-07 ④：回收站项目「彻底删除」（权限/二次确认/阻断/级联/备份）。"""
    import json as _json

    purge = lambda sid, pid, data=None: C.post(
        sid, BASE, '/projects/%d/purge' % pid, data or {})
    soft_delete = lambda pid: C.post(s_admin, BASE, '/projects/%d/delete' % pid)

    def audit_json(action, pid):
        raw = q1(DB, 'SELECT before_json FROM audit_logs WHERE action=? AND project_id=? '
                     'ORDER BY id DESC LIMIT 1', (action, pid)) or ''
        return _json.loads(raw) if raw else {}

    def audit_after(action, pid):
        raw = q1(DB, 'SELECT after_json FROM audit_logs WHERE action=? AND project_id=? '
                     'ORDER BY id DESC LIMIT 1', (action, pid)) or ''
        return _json.loads(raw) if raw else {}

    # 1) 非 admin 一律 403，项目不消失
    _, p_op = create_project(s_admin, 'QA-CR07-PG1', 'QA删除权限项目', [('科目', '1000', '0')])
    if p_op:
        soft_delete(p_op)
        s_op, _ = C.login(BASE, 'jbr', '123456')
        s_view, _ = C.login(BASE, 'viewer', '123456')
        r1 = purge(s_op, p_op, {'confirm_name': 'QA删除权限项目', 'confirm_irreversible': '1'})
        r2 = purge(s_view, p_op, {'confirm_name': 'QA删除权限项目', 'confirm_irreversible': '1'})
        check('CR07④彻底删除', 'operator/viewer 彻底删除被拒（403）且项目保留',
              r1.status_code == 403 and r2.status_code == 403
              and q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (p_op,)) == 1,
              'op=%s view=%s' % (r1.status_code, r2.status_code))

        # 2) 未软删的项目不能彻底删除（404）
        _, p_live = create_project(s_admin, 'QA-CR07-PG2', 'QA未软删项目', [('科目', '1000', '0')])
        r3 = purge(s_admin, p_live, {'confirm_name': 'QA未软删项目', 'confirm_irreversible': '1'})
        check('CR07④彻底删除', '未进回收站的项目彻底删除返回 404 且不删除',
              r3.status_code == 404
              and q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (p_live,)) == 1,
              'code=%s' % r3.status_code)

        # 3) 二次确认：名称不匹配 / 未勾选不可恢复 均不删除
        r4 = purge(s_admin, p_op, {'confirm_name': '错的项目名', 'confirm_irreversible': '1'},
                   )
        r4b = s_admin.get(BASE + '/projects?deleted=1')
        check('CR07④彻底删除', '确认名称不一致时拒绝删除并提示',
              q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (p_op,)) == 1
              and '名称输入不一致' in r4b.text, 'code=%s' % r4.status_code)
        r5 = purge(s_admin, p_op, {'confirm_name': 'QA删除权限项目', 'confirm_irreversible': ''})
        r5b = s_admin.get(BASE + '/projects?deleted=1')
        check('CR07④彻底删除', '未勾选「不可恢复」时拒绝删除并提示',
              q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (p_op,)) == 1
              and '不可恢复' in r5b.text, 'code=%s' % r5.status_code)

        # 4) 回收站列表：无业务项目渲染确认表单、有业务项目渲染禁用态
        page_clean = s_admin.get(BASE + '/projects?deleted=1').text
        check('CR07④彻底删除', '回收站无资金业务项目渲染彻底删除确认表单',
              'confirm_name' in page_clean or '确认彻底删除' in page_clean)

        # 5) 有资金业务：禁止彻底删除（只允许归档）
        _, p_money = create_project(s_admin, 'QA-CR07-PGM', 'QA有业务项目', [('科目', '5000', '0')])
        node_m = node_ids(p_money, 'first')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % node_m,
               {'action': 'apply', 'apply_amount': '1000'})
        soft_delete(p_money)
        r6 = purge(s_admin, p_money, {'confirm_name': 'QA有业务项目', 'confirm_irreversible': '1'},
                   )
        page_money = s_admin.get(BASE + '/projects?deleted=1').text
        blocked_audit = q1(DB, "SELECT COUNT(*) FROM audit_logs WHERE action='project.purge.blocked' "
                               "AND project_id=?", (p_money,))
        check('CR07④彻底删除', '有申请/开票/付款的项目禁止彻底删除并保留在回收站',
              q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (p_money,)) == 1
              and '只能归档' in page_money and blocked_audit >= 1,
              'blocked_audit=%s' % blocked_audit)

        # 6) 正常彻底删除：级联清理 + 审计 + 备份可打开 + 其它回收站项目不受影响
        n_before = q1(DB, 'SELECT COUNT(*) FROM payment_nodes WHERE project_id=?', (p_op,))
        r7 = purge(s_admin, p_op, {'confirm_name': 'QA删除权限项目', 'confirm_irreversible': '1'})
        left = dict(
            projects=q1(DB, 'SELECT COUNT(*) FROM projects WHERE id=?', (p_op,)),
            items=q1(DB, 'SELECT COUNT(*) FROM project_items WHERE project_id=?', (p_op,)),
            nodes=q1(DB, 'SELECT COUNT(*) FROM payment_nodes WHERE project_id=?', (p_op,)),
        )
        detail404 = s_admin.get(BASE + '/projects/%d' % p_op).status_code
        after = audit_after('project.purge', p_op)
        check('CR07④彻底删除', '彻底删除后项目/科目/节点全部清空、详情 404',
              r7.status_code == 302 and left == {'projects': 0, 'items': 0, 'nodes': 0}
              and detail404 == 404,
              'code=%s left=%s detail=%s nodes_before=%s' % (r7.status_code, left, detail404, n_before))
        check('CR07④彻底删除', '审计 project.purge 记录删除计数',
              bool(after) and (after.get('counts') or {}).get('projects') == 1,
              'after=%s' % str(after)[:120])

        before = audit_json('project.purge', p_op)
        bak = (before.get('backup') or {}).get('path')
        bak_ok = False
        bak_detail = 'path=%s' % bak
        if bak and os.path.exists(bak):
            try:
                bconn = sqlite3.connect(bak)
                try:
                    bak_ok = bconn.execute('SELECT COUNT(*) FROM projects WHERE id=?',
                                           (p_op,)).fetchone()[0] == 1
                finally:
                    bconn.close()
            except Exception as exc:
                bak_detail += ' err=%r' % exc
        check('CR07④彻底删除', '删除前已落备份且备份库可打开、含被删项目',
              bak_ok, bak_detail)

        # 7) 二次删除同一项目 → 404（无幽灵数据）
        r8 = purge(s_admin, p_op, {'confirm_name': 'QA删除权限项目', 'confirm_irreversible': '1'})
        check('CR07④彻底删除', '重复彻底删除同一项目返回 404', r8.status_code == 404,
              'code=%s' % r8.status_code)

        # 8) 另一个回收站项目不受影响
        page_after = s_admin.get(BASE + '/projects?deleted=1').text
        check('CR07④彻底删除', '彻底删除一个项目不影响其它回收站项目',
              'QA有业务项目' in page_after)



def _cr07_1_cases(s_admin):
    """CR-07 ①：合同识别并入「新建项目」页（三图上传 → 识别回填 → 草稿丢弃）。"""
    import io
    from PIL import Image, ImageDraw, ImageFont

    def _font(size=46):
        for fp in (r'C:\Windows\Fonts\simhei.ttf', r'C:\Windows\Fonts\msyh.ttc'):
            if os.path.exists(fp):
                try:
                    return ImageFont.truetype(fp, size)
                except Exception:
                    pass
        return None

    def png(lines):
        im = Image.new('RGB', (1500, 620), 'white')
        draw = ImageDraw.Draw(im)
        font = _font()
        y = 40
        for text in lines:
            if font:
                draw.text((50, y), text, font=font, fill='black')
            else:
                draw.text((50, y), text, fill='black')
            y += 92
        buf = io.BytesIO()
        im.save(buf, 'PNG')
        return buf.getvalue()

    def recognize(files, sess=None):
        data = {'shot_' + k: (name, blob, 'image/png') for k, (name, blob) in files.items()}
        return C.post(sess or s_admin, BASE, '/projects/new/recognize', files=data)

    amount = png(['合同总金额：165000.00 元', '税率：13%', '合同名称：QA 新建页识别'])
    pay = png(['首付款 40%', '进度款 50%', '验收款 8%', '质保金 2%', '付款方式：银行转账'])

    # 1) 新建页展示三图上传控件，且标注①②必传
    form = s_admin.get(BASE + '/projects/new')
    check('CR07①新建页识别', '新建页含三张截图上传控件且①②标注必传',
          all('shot_' + t in form.text for t in ('amount', 'payment', 'warranty'))
          and '必传' in form.text)

    # 2) 缺②被拒、不建草稿
    c0 = q1(DB, 'SELECT COUNT(*) FROM contract_files')
    r = recognize({'amount': ('a.png', amount)})
    page_after = s_admin.get(BASE + '/projects/new').text
    check('CR07①新建页识别', '只传①被拒并提示必传（不建草稿）',
          r.status_code == 302 and q1(DB, 'SELECT COUNT(*) FROM contract_files') == c0
          and '必传' in page_after)

    # 3) ①②上传成功 → 回新建页回填识别结果
    r2 = recognize({'amount': ('a.png', amount), 'payment': ('p.png', pay)})
    loc = r2.headers.get('Location', '')
    cid = None
    m = re.search(r'contract_id=(\d+)', loc)
    if m:
        cid = int(m.group(1))
    check('CR07①新建页识别', '①②上传后 302 回新建页并带草稿号',
          r2.status_code == 302 and '/projects/new' in loc and cid is not None,
          'loc=%s' % loc)
    if cid:
        check('CR07①新建页识别', '草稿落库（source=shots、project_id 为空、2 张截图）',
              q1(DB, "SELECT COUNT(*) FROM contract_files WHERE id=? AND source='shots' "
                     'AND project_id IS NULL', (cid,)) == 1
              and q1(DB, 'SELECT COUNT(*) FROM contract_screenshots WHERE contract_id=?',
                     (cid,)) == 2)
        filled = s_admin.get(BASE + '/projects/new?contract_id=%d' % cid).text
        check('CR07①新建页识别', '回填识别比例到新建表单（40/50/8/2）',
              all('value="%s.00"' % v in filled for v in ('40', '50', '8', '2')))
        # CR07-01：识别金额是 float，曾把 float 直接交给 parse_amount → 降级 0.00；
        # 开发 `addccb4` 改为先 str() 再解析，本断言转为正常断言。
        check('CR07①新建页识别', '回填识别合同金额到新建表单（165000.00）',
              'value="165000.00"' in filled,
              'amount_ok=%s' % ('value="165000.00"' in filled))

        # 4) operator 也可用（新建项目入口对他开放）
        s_op, _ = C.login(BASE, 'jbr', '123456')
        rop = s_op.get(BASE + '/projects/new')
        check('CR07①新建页识别', 'operator 可访问新建页与截图上传控件',
              rop.status_code == 200 and 'shot_amount' in rop.text)

        # 5) 丢弃草稿：截图与识别记录清空
        rd = C.post(s_admin, BASE, '/projects/new/discard', {'contract_id': str(cid)})
        check('CR07①新建页识别', '丢弃草稿后识别记录与截图删除',
              rd.status_code == 302
              and q1(DB, 'SELECT COUNT(*) FROM contract_files WHERE id=?', (cid,)) == 0
              and q1(DB, 'SELECT COUNT(*) FROM contract_screenshots WHERE contract_id=?',
                     (cid,)) == 0,
              'code=%s' % rd.status_code)



def _cr08_review_cases(s_admin):
    """CR-08 收尾批次 4 条遗留：备注三处同源 / change_note 操作人 / OCR 比例 / 截图文件头。"""
    import io as _io8
    import shutil as _sh8
    from openpyxl import load_workbook as _lw8
    from app.money import fmt_money as _fmt8

    def _sql8b(sql, args=()):
        conn = sqlite3.connect(DB)
        try:
            conn.execute(sql, args)
            conn.commit()
        finally:
            conn.close()

    # ---------- ①「未付异常备注」页面 / app/exporter / scripts 三处同源 ----------
    _, pn = create_project(s_admin, 'QA-CR08-NOTE', 'QA备注同源项目',
                           [('QA-CR08备注科目', '30000', '0')],
                           ratios={'node_types': ['first'], 'ratio_first': '100'})
    if pn:
        nn = node_ids(pn, 'first')[0]
        _sql8b('UPDATE payment_nodes SET applied_amount=?, paid_amount=? WHERE id=?',
                 ('32000', '34000', nn))
        expected_note = ('超付申请 %s；超额申请 %s'
                         % (_fmt8(2000, symbol=True), _fmt8(2000, symbol=True)))

        rep = s_admin.get(BASE + '/reports', timeout=60).text
        row_page = ''
        for tr in re.findall(r'<tr[^>]*>.*?</tr>', rep, re.S):
            if 'QA-CR08-NOTE' in tr:
                row_page = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', tr))
                break
        check('CR08', '报表页「未付异常备注」与模型同源（超付申请+超额申请）',
              expected_note in row_page, '期望=%r 页面行=%r' % (expected_note, row_page[:220]))

        def _report_note(wb):
            for ws_ in wb.worksheets:
                rows_ = list(ws_.iter_rows(values_only=True))
                if not rows_:
                    continue
                hdr_ = [str(c) if c is not None else '' for c in rows_[0]]
                if '未付异常备注' not in hdr_ or '项目编号' not in hdr_:
                    continue
                i_note = hdr_.index('未付异常备注')
                i_no = hdr_.index('项目编号')
                for row_ in rows_[1:]:
                    if str(row_[i_no] or '') == 'QA-CR08-NOTE':
                        note = str(row_[i_note] or '')
                        if note:
                            return note
                        for cell in row_:
                            if cell and '超付申请' in str(cell):
                                return str(cell)
                        return ''
            return None

        resp_rep = s_admin.get(BASE + '/reports/export.xlsx', timeout=60)
        note_web = None
        try:
            note_web = _report_note(_lw8(_io8.BytesIO(resp_rep.content)))
        except Exception as e:
            check('CR08', '报表导出 xlsx 可解析', False,
                  'status=%s %r' % (resp_rep.status_code, e))
        check('CR08', 'Web 报表导出「未付异常备注」与页面一致',
              note_web == expected_note, '导出=%r 期望=%r' % (note_web, expected_note))

        tmpd = tempfile.mkdtemp(prefix='qa_cr08_exp_')
        try:
            dbcopy = os.path.join(tmpd, 'copy.db')
            # WAL 模式下直接拷 .db 会丢未 checkpoint 的数据，用 backup API 取一致快照
            _src8 = sqlite3.connect(DB)
            _dst8 = sqlite3.connect(dbcopy)
            try:
                _src8.backup(_dst8)
            finally:
                _dst8.close()
                _src8.close()
            outdir = os.path.join(tmpd, 'out')
            os.makedirs(outdir, exist_ok=True)
            env = os.environ.copy()
            env['PYTHONIOENCODING'] = 'utf-8'
            env['PYTHONUTF8'] = '1'
            proc = subprocess.run(
                [sys.executable, os.path.join(PROJECT_ROOT, 'scripts', 'export_excel.py'),
                 '--db', dbcopy, '--out', outdir, '--no-audit'],
                cwd=PROJECT_ROOT, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=180, env=env)
            note_cli = None
            for name in sorted(os.listdir(outdir)):
                if not name.lower().endswith('.xlsx'):
                    continue
                note_cli = _report_note(_lw8(os.path.join(outdir, name)))
                if note_cli is not None:
                    break
            check('CR08', '命令行导出「未付异常备注」与页面/Web 导出同源',
                  proc.returncode == 0 and note_cli == expected_note,
                  'rc=%s 脚本=%r 期望=%r err=%s' % (
                      proc.returncode, note_cli, expected_note,
                      (proc.stderr or '')[-200:]))
        finally:
            _sh8.rmtree(tmpd, ignore_errors=True)

    # ---------- ② 合同变更冻结节点：change_note 记操作人 ----------
    _, pc = create_project(s_admin, 'QA-CR08-CH', 'QA变更操作人项目',
                           [('QA-CR08变更科目', '30000', '0')])
    if pc:
        nc = node_ids(pc, 'first')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % nc,
               {'action': 'apply', 'apply_amount': '100',
                'apply_no': C.next_apply_no('QA-CR08-CH')})
        iid_c = item_ids(pc)[0]
        contract_change(s_admin, pc, {iid_c: '40000'})
        rows_c = q(DB, 'SELECT change_note, updated_by FROM payment_nodes WHERE id=?', (nc,))
        note_c = (rows_c[0][0] or '') if rows_c else ''
        upd_c = rows_c[0][1] if rows_c else None
        admin_id = q1(DB, "SELECT id FROM users WHERE username='admin'")
        check('CR08', '合同变更冻结节点写 change_note 并记录 updated_by（操作人）',
              '已冻结' in note_c and upd_c == admin_id,
              'note=%r updated_by=%r admin_id=%r' % (note_c, upd_c, admin_id))
        check('CR08', '冻结节点 change_note 文本中可直接看到操作人',
              '操作人' in note_c or 'admin' in note_c,
              'note=%r' % (note_c,))
        page_c = s_admin.get(BASE + '/projects/%d' % pc, timeout=60).text
        check('CR08', '详情页可看到该冻结备注（含操作人）',
              '已冻结' in page_c and ('操作人' in page_c or 'admin' in page_c),
              '详情页未显示操作人')

    # ---------- ③ OCR 比例：收紧后不误报且主链路不回归 ----------
    from app.contract_engine import extract_ratios as _er

    def _rt(text):
        return {k: v[0] for k, v in _er(text).items()}

    simple = _rt('首付款 40%\n进度款 50%\n验收款 8%\n质保金 2%')
    check('CR08', 'OCR 比例：简单比例行全部识别（主链路不回归）',
          simple == {'first': 0.4, 'progress': 0.5, 'acceptance': 0.08,
                     'warranty': 0.02}, '%s' % simple)
    natural = _rt('首付款：合同签订后支付 40%\n进度款：到货验收后支付 50%'
                  '\n验收款：验收合格后支付 8%\n质保金：质保期满支付 2%')
    check('CR08', 'OCR 比例：自然句式（…后支付 40%）仍能识别（主链路不回归）',
          natural == {'first': 0.4, 'progress': 0.5, 'acceptance': 0.08,
                      'warranty': 0.02}, '%s' % natural)
    tricky = _rt('首付款 40%\n进度款：到货验收后支付 50%\n验收款 8%\n质保金 2%')
    check('CR08', 'OCR 比例：进度款行含「验收」不再误判为验收款',
          tricky.get('acceptance') == 0.08 and tricky.get('progress') == 0.5,
          '%s' % tricky)

    # ---------- ④ 截图上传：文件头（魔数）校验 ----------
    from PIL import Image as _Img8

    def _png8(lines=('QA CR08',)):
        im = _Img8.new('RGB', (620, 220), 'white')
        buf = _io8.BytesIO()
        im.save(buf, 'PNG')
        return buf.getvalue()

    good = _png8()
    cnt0 = q1(DB, 'SELECT COUNT(*) FROM contract_files')
    r_fake = C.post(s_admin, BASE, '/contracts/shots',
                    files={'shot_amount': ('fake.png', b'this is not a png', 'image/png'),
                           'shot_payment': ('pay.png', good, 'image/png')})
    flash_fake = ''
    if r_fake.status_code == 302:
        flash_fake = s_admin.get(BASE + (r_fake.headers.get('Location') or '/contracts'),
                                 timeout=60).text
    cnt1 = q1(DB, 'SELECT COUNT(*) FROM contract_files')
    check('CR08', '伪造 PNG（文件头非法）上传被拒且不落库',
          r_fake.status_code == 302 and cnt1 == cnt0,
          'code=%s cnt=%s→%s' % (r_fake.status_code, cnt0, cnt1))
    check('CR08', '非法文件头提示为中文（含「文件」或「图片」）',
          ('文件' in flash_fake or '图片' in flash_fake),
          '未看到中文提示')

    def _valid_shots():
        out = {}
        for st, txt in (('amount', '合同总金额：120000.00 元'),
                        ('payment', '首付款 40%')):
            im = _Img8.new('RGB', (1200, 400), 'white')
            buf = _io8.BytesIO()
            im.save(buf, 'PNG')
            out['shot_' + st] = (st + '.png', buf.getvalue(), 'image/png')
        return out

    r_ok = C.post(s_admin, BASE, '/contracts/shots', files=_valid_shots())
    cnt2 = q1(DB, 'SELECT COUNT(*) FROM contract_files')
    check('CR08', '合法 PNG 文件头校验通过（正常建草稿）',
          r_ok.status_code == 302 and cnt2 == cnt1 + 1,
          'code=%s cnt=%s→%s' % (r_ok.status_code, cnt1, cnt2))


def _cr07_nodeset_cases(s_admin):
    """CR-07 v1.4 §13：合同变更只以实际存在的付款节点为准（至少 1 个即可）。

    A-20 单节点可变更；A-21 双/三节点按现存节点分摊、尾差归现存靠后项；
    A-24 四节点老项目行为不变；A-22 全冻结且新总额≠冻结合计仍阻断；
    A-23 科目无节点提示「没有付款节点」不 500。
    """
    XF = 'CR07-NODESET'  # 开发 commit 到齐后统一摘除

    def sql_exec(sql, args=()):
        conn = sqlite3.connect(DB)
        conn.execute(sql, args)
        conn.commit()
        conn.close()

    def rows(sql, args=()):
        return q(DB, sql, args)

    def dues_of(pid):
        return {t: d2(v) for t, v in rows(
            'SELECT node_type, due_amount FROM payment_nodes WHERE project_id=?', (pid,))}

    def node_row(pid, nt):
        got = rows('SELECT id, node_name, ratio, due_amount, applied_amount, '
                   'invoice_amount, paid_amount, status FROM payment_nodes '
                   'WHERE project_id=? AND node_type=?', (pid, nt))
        return got[0] if got else None

    def item_total(pid):
        return d2(q1(DB, 'SELECT original_amount FROM project_items '
                         'WHERE project_id=? ORDER BY id', (pid,)) or 0)

    def change_audits(pid):
        return q1(DB, "SELECT COUNT(*) FROM audit_logs WHERE action='project.contract_change' "
                      'AND project_id=?', (pid,)) or 0

    # ---------- A-20：单节点（验收款 100%）项目可完成合同变更 ----------
    _, p1 = create_project(s_admin, 'QA-NODESET-1', 'QA单节点变更',
                           [('合同价款', '950')], ratios={'ratio_acceptance': '100'})
    if p1:
        iid1 = item_ids(p1)[0]
        n1_before = node_row(p1, 'acceptance')
        r1, r2 = contract_change(s_admin, p1, {iid1: '1200'})
        n1_after = node_row(p1, 'acceptance')
        check('CR07§13', 'A-20 单节点（仅验收款 100%）项目可发起并完成合同变更',
              r1.status_code == 200 and r2 is not None and r2.status_code == 302
              and dues_of(p1) == {'acceptance': d2('1200')},
              'r1=%s r2=%s dues=%s' % (r1.status_code,
                                       getattr(r2, 'status_code', None), dues_of(p1)),
              xfail=None)
        check('CR07§13', 'A-20 差额全部落该节点、节点名称与比例不变',
              n1_before is not None and n1_after is not None
              and n1_after[1] == n1_before[1] and n1_after[2] == n1_before[2]
              and '验收款' in (n1_after[1] or '')
              and d2(n1_after[3]) == d2('1200') and d2(n1_after[3]) - d2(n1_before[3]) == d2('250'),
              'before=%s after=%s' % (n1_before, n1_after),
              xfail=None)
        last = rows("SELECT before_json, after_json FROM audit_logs "
                    "WHERE action='project.contract_change' AND project_id=? "
                    'ORDER BY id DESC LIMIT 1', (p1,))
        check('CR07§13', 'A-20 合同变更写审计（before/after 含 950→1200）',
              change_audits(p1) == 1 and last and '950' in (last[0][0] or '')
              and '1200' in (last[0][1] or ''),
              'audits=%s before=%s after=%s' % (
                  change_audits(p1),
                  (last[0][0] if last else '')[:120], (last[0][1] if last else '')[:120]),
              xfail=None)
    else:
        check('CR07§13', 'A-20 单节点（仅验收款 100%）项目可发起并完成合同变更', False,
              '单节点项目创建失败', xfail=None)

    # ---------- A-21：双节点按现存节点原应付比例分摊、尾差归现存靠后项 ----------
    _, p2 = create_project(s_admin, 'QA-NODESET-2', 'QA双节点变更',
                           [('合同价款', '1000')],
                           ratios={'ratio_first': '30', 'ratio_acceptance': '70'})
    if p2:
        iid2 = item_ids(p2)[0]
        r1, r2 = contract_change(s_admin, p2, {iid2: '1500'})
        d2m = dues_of(p2)
        check('CR07§13', 'A-21 双节点（首付+验收）按原应付比例分摊：450/1050、合计=1500',
              r2 is not None and r2.status_code == 302
              and d2m == {'first': d2('450'), 'acceptance': d2('1050')},
              'r2=%s dues=%s' % (getattr(r2, 'status_code', None), d2m),
              xfail=None)
        r1, r2 = contract_change(s_admin, p2, {iid2: '100.05'})
        d2m = dues_of(p2)
        check('CR07§13', 'A-21 双节点尾差归现存靠后项（验收款）：100.05 → 30.02/70.03',
              r2 is not None and r2.status_code == 302
              and d2m == {'first': d2('30.02'), 'acceptance': d2('70.03')},
              'r2=%s dues=%s' % (getattr(r2, 'status_code', None), d2m),
              xfail=None)
    else:
        check('CR07§13', 'A-21 双节点（首付+验收）按原应付比例分摊：450/1050、合计=1500', False,
              '双节点项目创建失败', xfail=None)
        check('CR07§13', 'A-21 双节点尾差归现存靠后项（验收款）：100.05 → 30.02/70.03', False,
              '双节点项目创建失败', xfail=None)

    # ---------- A-21：三节点（缺质保金）成功、尾差归现存靠后项 ----------
    _, p3 = create_project(s_admin, 'QA-NODESET-3', 'QA三节点变更',
                           [('合同价款', '100.00')],
                           ratios={'ratio_first': '30', 'ratio_progress': '40',
                                   'ratio_acceptance': '30'})
    if p3:
        iid3 = item_ids(p3)[0]
        r1, r2 = contract_change(s_admin, p3, {iid3: '100.01'})
        d3m = dues_of(p3)
        check('CR07§13', 'A-21 三节点（缺质保金）可变更，100.01 → 30.00/40.00/30.01 合计守恒',
              r2 is not None and r2.status_code == 302
              and d3m == {'first': d2('30.00'), 'progress': d2('40.00'),
                          'acceptance': d2('30.01')},
              'r2=%s dues=%s' % (getattr(r2, 'status_code', None), d3m),
              xfail=None)
    else:
        check('CR07§13', 'A-21 三节点（缺质保金）可变更，100.01 → 30.00/40.00/30.01 合计守恒',
              False, '三节点项目创建失败', xfail=None)

    # ---------- A-24：四节点老项目行为与 CR-06 基线一致 ----------
    _, p4 = create_project(s_admin, 'QA-NODESET-4', 'QA四节点变更',
                           [('合同价款', '100000', '6%')])
    if p4:
        iid4 = item_ids(p4)[0]
        r1, r2 = contract_change(s_admin, p4, {iid4: '120000'})
        d4m = dues_of(p4)
        check('CR07§13', 'A-24 四节点老项目 100000→120000 分摊与基线一致'
                         '（36000/62400/18000/3600）',
              r2 is not None and r2.status_code == 302
              and d4m == {'first': d2('36000'), 'progress': d2('62400'),
                          'acceptance': d2('18000'), 'warranty': d2('3600')},
              'r2=%s dues=%s' % (getattr(r2, 'status_code', None), d4m),
              xfail=None)
        # 首付冻结后，差额只分给三个未冻结节点
        n4f = node_ids(p4, 'first')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % n4f,
               {'action': 'apply', 'apply_amount': '30000'})
        frozen_vals = _node_vals(n4f)
        r1, r2 = contract_change(s_admin, p4, {iid4: '150000'})
        d4b = dues_of(p4)
        rest = d2(sum(v for t, v in d4b.items() if t != 'first'))
        rest_expected = d2(d2('150000') - frozen_vals['due'])
        check('CR07§13', 'A-24 四节点首付冻结后差额只分未冻结节点、冻结节点不变',
              r2 is not None and r2.status_code == 302
              and d4b['first'] == frozen_vals['due'] and _node_vals(n4f) == frozen_vals
              and rest == rest_expected and abs(sum(d4b.values()) - 150000) < 0.01,
              'r2=%s dues=%s frozen=%s rest=%s expected=%s' % (
                  getattr(r2, 'status_code', None), d4b, frozen_vals, rest, rest_expected),
              xfail=None)
    else:
        check('CR07§13', 'A-24 四节点老项目 100000→120000 分摊与基线一致'
                         '（36000/62400/18000/3600）', False, '四节点项目创建失败', xfail=None)
        check('CR07§13', 'A-24 四节点首付冻结后差额只分未冻结节点、冻结节点不变', False,
              '四节点项目创建失败', xfail=None)

    # ---------- A-22：全冻结且新总额 ≠ 冻结应付合计 → 仍阻断、提示不变 ----------
    _, p5 = create_project(s_admin, 'QA-NODESET-5', 'QA全冻结变更',
                           [('合同价款', '950')], ratios={'ratio_acceptance': '100'})
    if p5:
        iid5 = item_ids(p5)[0]
        n5 = node_ids(p5, 'acceptance')[0]
        C.post(s_admin, BASE, '/nodes/%d/update' % n5,
               {'action': 'apply', 'apply_amount': '100'})
        vals_before = _node_vals(n5)
        audits_before = change_audits(p5)
        r1, r2 = contract_change(s_admin, p5, {iid5: '1200'})
        check('CR07§13', 'A-22 全冻结且新总额≠冻结合计仍阻断（提示「必须等于…冻结节点应付合计」）',
              r1.status_code == 200 and r2 is None
              and '必须等于冻结节点应付合计' in (r1.text or '')
              and item_total(p5) == d2('950'),
              'r1=%s r2=%s 提示=%s' % (r1.status_code, getattr(r2, 'status_code', None),
                                       '必须等于冻结节点应付合计' in (r1.text or '')),
              xfail=None)
        check('CR07§13', 'A-22 阻断不改节点、不写变更审计',
              _node_vals(n5) == vals_before and change_audits(p5) == audits_before,
              'node=%s audits=%s→%s' % (_node_vals(n5), audits_before, change_audits(p5)),
              xfail=None)
    else:
        check('CR07§13', 'A-22 全冻结且新总额≠冻结合计仍阻断（提示「必须等于…冻结节点应付合计」）',
              False, '单节点项目创建失败', xfail=None)
        check('CR07§13', 'A-22 阻断不改节点、不写变更审计', False, '依赖上一条', xfail=None)

    # ---------- A-23：科目无任何节点 → 提示「没有付款节点」，不 500 ----------
    _, p6 = create_project(s_admin, 'QA-NODESET-6', 'QA无节点变更',
                           [('合同价款', '1000')], ratios={'ratio_acceptance': '100'})
    if p6:
        iid6 = item_ids(p6)[0]
        for (nid6,) in rows('SELECT id FROM payment_nodes WHERE project_id=?', (p6,)):
            sql_exec('DELETE FROM node_action_tokens WHERE node_id=?', (nid6,))
        sql_exec('DELETE FROM payment_nodes WHERE project_id=?', (p6,))
        audits_before = change_audits(p6)
        r1, r2 = contract_change(s_admin, p6, {iid6: '1200'})
        check('CR07§13', 'A-23 科目无任何节点时阻断并提示「没有付款节点」（非 500）',
              r1.status_code == 200 and r2 is None
              and '没有付款节点' in (r1.text or '')
              and item_total(p6) == d2('1000'),
              'r1=%s r2=%s 提示=%s' % (r1.status_code, getattr(r2, 'status_code', None),
                                       '没有付款节点' in (r1.text or '')),
              xfail='CR07-NODESET')
        check('CR07§13', 'A-23 无节点阻断不写库、不写变更审计',
              change_audits(p6) == audits_before and q1(
                  DB, 'SELECT COUNT(*) FROM payment_nodes WHERE project_id=?', (p6,)) == 0,
              'audits=%s→%s' % (audits_before, change_audits(p6)),
              xfail=None)
    else:
        check('CR07§13', 'A-23 科目无任何节点时阻断并提示「没有付款节点」（非 500）', False,
              '项目创建失败', xfail=None)
        check('CR07§13', 'A-23 无节点阻断不写库、不写变更审计', False, '依赖上一条', xfail=None)


def run(server):
    global DB, BASE, APP, UPLOAD_DIR
    DB, BASE, APP, UPLOAD_DIR = server.db_path, server.base, server.app, server.upload_dir
    print('临时数据库: %s' % DB)
    print('随机端口服务: %s' % BASE)
    check('框架', '测试数据库不在项目 instance 目录', os.path.abspath(DB) != C.INSTANCE_DB, DB)
    section('########## 1. 会话与 Cookie ##########', lambda: _sessions())
    s_admin, _ = C.login(BASE, 'admin', 'admin123')
    pid_a = pid_c = ct1 = None

    def perms():
        nonlocal pid_a, pid_c, ct1
        pid_a, pid_c, ct1 = _permissions(s_admin)
    section('########## 2. 权限矩阵 ##########', perms)
    section('########## 3. 上传安全 ##########', lambda: _upload_security(s_admin))
    if pid_a and pid_c:
        section('########## 4. 状态流转与金额完整性 ##########', lambda: _state_and_money(s_admin, pid_a, pid_c))
    section('########## 5. 数据准确性 ##########', lambda: _data_accuracy(s_admin))
    if ct1:
        section('########## 6. 合同确认 ##########', lambda: _contracts(s_admin, ct1))
    section('########## 7. 并发写 ##########', lambda: _concurrency(s_admin))
    if pid_a and ct1:
        section('########## 8. 审计与配置 ##########', lambda: _audit_and_config(s_admin, pid_a, ct1))
    section('########## 9. 审计留痕（批次 3 验收） ##########', lambda: _audit_trails(s_admin))
    section('########## 10. 安全基线（批次 4a 验收） ##########', lambda: _security_baseline(s_admin))
    section('########## 11. 密码与登录限速（批次 4b 验收） ##########', lambda: _batch4b_security(s_admin))
    section('########## 11a. 会话失效补充（4b） ##########', lambda: _session_invalidation_cases(s_admin))
    section('########## 11b. 事务语义（审计与业务同事务） ##########', lambda: _tx_semantics(s_admin))
    section('########## 11c. 软删除与时间口径（下一批次验收） ##########', lambda: _soft_delete_cases(s_admin))
    section('########## 11d. 归档只读（批次 5） ##########', lambda: _archived_readonly_cases(s_admin))
    section('########## 11e. 合同变更（CR-04） ##########', lambda: _batch8_change_cases(s_admin))
    section('########## 11f. 三本账并列（CR-04） ##########', lambda: _three_books_cases(s_admin))
    section('########## 11g. 比例必填（CR-04） ##########', lambda: _ratio_required_cases(s_admin))
    section('########## 11h. 令牌与刷新（需求⑤） ##########', lambda: _stale_token_cases(s_admin))
    section('########## 11h-b. 令牌语义（CR-05 §8.4） ##########', lambda: _token_semantics_cases(s_admin))
    section('########## 11i. 单号·多笔付款·字段改名（CR-05 ③④⑥） ##########', lambda: _cr05_cases(s_admin))
    section('########## 11j. 按模板上传关键信息截图（CR-05 需求①） ##########', lambda: _shot_cases(s_admin))
    section('########## 11k. CR-05 最终补充（②质保/③单号/⑤令牌/⑥上限/①兜底） ##########', lambda: _cr05_final_cases(s_admin))
    section('########## 11l. CR-06 付款/未付口径与冻结范围 ##########', lambda: _cr06_cases(s_admin))
    section('########## 11m. CR-06 评审修正（文案/未付异常归位/N+1） ##########', lambda: _cr06_review_cases(s_admin))
    section('########## 11n. CR-07 ③ 付款节点科目列展示 ##########', lambda: _cr07_3_cases(s_admin))
    section('########## 11o. CR-07 ② 勾选式付款节点 ##########', lambda: _cr07_2_cases(s_admin))
    section('########## 11p. CR-07 ④ 回收站彻底删除 ##########', lambda: _cr07_4_cases(s_admin))
    section('########## 11q. CR-07 ① 新建页截图识别 ##########', lambda: _cr07_1_cases(s_admin))
    section('########## 11r. CR-08 收尾复核（4 条遗留） ##########', lambda: _cr08_review_cases(s_admin))
    section('########## 11s. CR-07 v1.4 §13 合同变更节点集合口径 ##########', lambda: _cr07_nodeset_cases(s_admin))
    section('########## 12. 导出（批次 6a） ##########', lambda: _batch6_export_import(s_admin))
    section('########## 12. 审计补充（批次 3 补测，末项会删临时库 audit_logs） ##########', lambda: _audit_extras(s_admin))
