"""tools/verify_move.py: the move checker must catch every change that is not a pure move."""
import ast
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import verify_move as vm


def src(text):
    return textwrap.dedent(text).lstrip('\n')


OLD_SERVER = src('''
    """Board."""
    import os
    import time
    from pathlib import Path
    DATA_DIR = Path(os.environ.get('BOARD_DATA_DIR') or Path.home() / '.codex' / 'session-board-ui')
    UPLOADS_DIR = DATA_DIR / 'uploads'


    def prune(now=None):
        """Drop old drafts."""
        now = time.time() if now is None else now
        removed = 0
        # keep a day of drafts
        for path in UPLOADS_DIR.iterdir():
            if now - path.stat().st_mtime > 86400:
                removed += 1
                path.unlink()
        return removed


    def handler(path):
        if path == '/':
            return prune()
        return None
    ''')

NEW_SERVER = src('''
    """Board."""
    from tatai.core.uploads import prune


    def handler(path):
        if path == '/':
            return prune()
        return None
    ''')

NEW_PATHS = src('''
    import os
    from pathlib import Path
    from tatai import identity
    DATA_DIR = Path(os.environ.get(identity.ENV_DATA_DIR) or Path.home() / '.codex' / 'session-board-ui')
    UPLOADS_DIR = DATA_DIR / 'uploads'
    ''')

NEW_UPLOADS = src('''
    """Uploaded images."""
    import time
    from tatai import paths


    def prune(now=None):
        """Drop old drafts."""
        now = time.time() if now is None else now
        removed = 0
        # keep a day of drafts
        for path in paths.UPLOADS_DIR.iterdir():
            if now - path.stat().st_mtime > 86400:
                removed += 1
                path.unlink()
        return removed
    ''')

MAPPING = {'rules': [
    {'from': 'DATA_DIR', 'to': 'paths.DATA_DIR'},
    {'from': 'UPLOADS_DIR', 'to': 'paths.UPLOADS_DIR'},
    {'literal': 'BOARD_DATA_DIR', 'to': 'identity.ENV_DATA_DIR', 'where': ['tatai.paths:DATA_DIR']},
]}


def new_tree(**overrides):
    files = {'scripts/server.py': NEW_SERVER, 'tatai/__init__.py': '', 'tatai/core/__init__.py': '',
             'tatai/identity.py': "ENV_DATA_DIR = 'BOARD_DATA_DIR'\n", 'tatai/paths.py': NEW_PATHS,
             'tatai/core/uploads.py': NEW_UPLOADS}
    files.update(overrides)
    return {path: text for path, text in files.items() if text is not None}


def analyse(old, new, mapping=MAPPING):
    return vm.analyse(vm.Revision('old', old), vm.Revision('new', new), vm.Mapping(mapping))


def item(report, old_key):
    for section in ('moved', 'in_place', 'fragments'):
        for entry in report[section]:
            if entry['old'] == old_key:
                return entry
    raise AssertionError(f'{old_key} not reported: {report}')


class PureMoveTest(unittest.TestCase):
    def test_a_move_with_mapped_renames_has_nothing_to_explain(self):
        report = analyse({'scripts/server.py': OLD_SERVER}, new_tree())
        self.assertEqual(report['issues'], [])
        prune = item(report, 'server:prune')
        self.assertEqual((prune['new'], prune['status']), ('tatai.core.uploads:prune', 'renamed'))
        self.assertEqual(prune['applied'], {'UPLOADS_DIR → paths.UPLOADS_DIR': 1})
        self.assertEqual(item(report, 'server:UPLOADS_DIR')['status'], 'identical')
        self.assertEqual(item(report, 'server:DATA_DIR')['applied'],
                         {"'BOARD_DATA_DIR' → identity.ENV_DATA_DIR": 1})
        self.assertEqual(report['in_place'], [], 'handler still calls the same prune through its import')
        self.assertEqual([d['new'] for d in report['new_defs']], ['tatai.identity:ENV_DATA_DIR'])
        self.assertIn('tatai.core.uploads: from tatai import paths',
                      [f"{i['module']}: {i['text']}" for i in report['imports'] if i['change'] == 'added'])

    def test_identical_trees_report_nothing(self):
        report = analyse({'scripts/server.py': OLD_SERVER}, {'scripts/server.py': OLD_SERVER})
        self.assertEqual((report['moved'], report['in_place'], report['issues']), ([], [], []))


class OtherChangesAreCaughtTest(unittest.TestCase):
    def assert_other(self, uploads, *, key='server:prune', mapping=MAPPING, **extra):
        report = analyse({'scripts/server.py': OLD_SERVER}, new_tree(**{'tatai/core/uploads.py': uploads}, **extra),
                         mapping)
        entry = item(report, key)
        self.assertEqual(entry['status'], 'other', entry)
        self.assertIn(f"{entry['old']} → {entry['new']}", report['issues'])
        return entry

    def test_a_changed_literal(self):
        entry = self.assert_other(NEW_UPLOADS.replace('86400', '86401'))
        self.assertTrue(any('86401' in line for line in entry['diff']))

    def test_two_swapped_statements(self):
        swapped = NEW_UPLOADS.replace('            removed += 1\n            path.unlink()\n',
                                      '            path.unlink()\n            removed += 1\n')
        self.assertNotEqual(swapped, NEW_UPLOADS)
        self.assert_other(swapped)

    def test_a_quietly_changed_comparison(self):
        self.assert_other(NEW_UPLOADS.replace('st_mtime > 86400', 'st_mtime >= 86400'))

    def test_a_rename_the_mapping_does_not_allow(self):
        self.assert_other(NEW_UPLOADS.replace('if now - path', 'if time.time() - path'))

    def test_a_missing_import_in_the_new_module(self):
        entry = self.assert_other(NEW_UPLOADS.replace('import time\n', ''))
        self.assertTrue(any(problem.startswith('time ') for problem in entry['problems']), entry['problems'])

    def test_a_name_that_now_means_something_else(self):
        other = NEW_UPLOADS.replace('import time\n', 'import mytime as time\n')
        entry = self.assert_other(other, **{'scripts/mytime.py': 'def time():\n    return 0\n'})
        self.assertTrue(any('time 的指向变了' in problem for problem in entry['problems']), entry['problems'])

    def test_a_rule_pointing_at_a_different_definition_is_rejected(self):
        uploads = NEW_UPLOADS.replace('from tatai import paths', 'from tatai import elsewhere as paths')
        entry = self.assert_other(uploads, **{'tatai/elsewhere.py': "from pathlib import Path\nUPLOADS_DIR = Path('/x')\n"})
        self.assertTrue(any('映射规则在此处不成立' in problem for problem in entry['problems']), entry['problems'])

    def test_a_rule_does_not_rewrite_a_local_variable(self):
        old = OLD_SERVER.replace('    removed = 0\n', '    removed = 0\n    UPLOADS_DIR = Path("/tmp")\n')
        new = NEW_UPLOADS.replace('    removed = 0\n', '    removed = 0\n    UPLOADS_DIR = Path("/tmp")\n')
        report = analyse({'scripts/server.py': old}, new_tree(**{'tatai/core/uploads.py': new}))
        self.assertEqual(item(report, 'server:prune')['status'], 'other')

    def test_a_rename_target_shadowed_by_a_local(self):
        # `paths` is a parameter here, so `paths.UPLOADS_DIR` would read the argument, not the module.
        old = OLD_SERVER.replace('def prune(now=None):', 'def prune(now=None, paths=()):')
        new = NEW_UPLOADS.replace('def prune(now=None):', 'def prune(now=None, paths=()):')
        report = analyse({'scripts/server.py': old}, new_tree(**{'tatai/core/uploads.py': new}))
        entry = item(report, 'server:prune')
        self.assertEqual(entry['status'], 'other')
        self.assertTrue(any('paths 在这里是局部变量' in problem for problem in entry['problems']), entry['problems'])

    def test_a_scoped_rule_for_a_module_that_imports_differently(self):
        old = OLD_SERVER.replace('def prune(now=None):', 'def prune(now=None, paths=()):')
        new = (NEW_UPLOADS.replace('def prune(now=None):', 'def prune(now=None, paths=()):')
               .replace('from tatai import paths', 'import tatai.paths')
               .replace('in paths.UPLOADS_DIR', 'in tatai.paths.UPLOADS_DIR'))
        mapping = dict(MAPPING, rules=MAPPING['rules'] + [
            {'from': 'UPLOADS_DIR', 'to': 'tatai.paths.UPLOADS_DIR', 'where': ['tatai.core.uploads']}])
        report = analyse({'scripts/server.py': old}, new_tree(**{'tatai/core/uploads.py': new}), mapping)
        self.assertEqual(item(report, 'server:prune')['status'], 'renamed')
        self.assertEqual(report['issues'], [])

    def test_a_literal_rule_needs_the_same_value(self):
        report = analyse({'scripts/server.py': OLD_SERVER},
                         new_tree(**{'tatai/identity.py': "ENV_DATA_DIR = 'BOARD_DATA'\n"}))
        self.assertEqual(item(report, 'server:DATA_DIR')['status'], 'other')

    def test_a_changed_comment(self):
        report = analyse({'scripts/server.py': OLD_SERVER},
                         new_tree(**{'tatai/core/uploads.py': NEW_UPLOADS.replace('a day of', 'one day of')}))
        entry = item(report, 'server:prune')
        self.assertEqual(entry['status'], 'renamed')
        self.assertEqual(entry['comments'], {'old': ['# keep a day of drafts'], 'new': ['# keep one day of drafts']})
        self.assertIn('server:prune → tatai.core.uploads:prune', report['issues'])
        self.assertEqual([c['text'] for c in report['comments_removed']], ['# keep a day of drafts'])

    def test_a_module_dependent_name_in_moved_code(self):
        old = OLD_SERVER.replace('    removed = 0\n', '    removed = len(__file__)\n')
        new = NEW_UPLOADS.replace('    removed = 0\n', '    removed = len(__file__)\n')
        report = analyse({'scripts/server.py': old}, new_tree(**{'tatai/core/uploads.py': new}))
        entry = item(report, 'server:prune')
        self.assertEqual(entry['status'], 'other')
        self.assertTrue(any('__file__' in problem for problem in entry['problems']))

    def test_a_copy_instead_of_a_move(self):
        report = analyse({'scripts/server.py': OLD_SERVER},
                         {'scripts/server.py': OLD_SERVER, 'tatai/__init__.py': '',
                          'tatai/copied.py': src('''
                              import time


                              def handler(path):
                                  if path == '/':
                                      return prune()
                                  return None
                              ''')})
        self.assertEqual(report['copies'], [{'new': 'tatai.copied:handler', 'same_as': ['server:handler']}])
        self.assertIn('复制而不是搬迁：tatai.copied:handler', report['issues'])
        unrelated = {'explained': [{'statement': 'server', 'contains': 'x', 'reason': 'a statement, not the copy'}]}
        report = analyse({'scripts/server.py': OLD_SERVER},
                         {'scripts/server.py': OLD_SERVER, 'tatai/__init__.py': '',
                          'tatai/copied.py': 'def handler(path):\n    if path == \'/\':\n        return prune()\n    return None\n'},
                         unrelated)
        self.assertIn('复制而不是搬迁：tatai.copied:handler', report['issues'])


class DefinitionsAndStatementsTest(unittest.TestCase):
    def test_disappeared_and_new_definitions(self):
        old = OLD_SERVER + '\n\ndef unused():\n    return 1\n'
        report = analyse({'scripts/server.py': old}, new_tree(**{'tatai/core/extra.py': 'def fresh():\n    return 2\n'}))
        self.assertEqual(report['gone'], [{'old': 'server:unused', 'kind': 'function'}])
        self.assertIn('消失：server:unused', report['issues'])
        self.assertIn({'new': 'tatai.core.extra:fresh', 'kind': 'function'}, report['new_defs'])
        explained = dict(MAPPING, explained=[{'def': 'server:unused', 'reason': 'dead code'}])
        report = analyse({'scripts/server.py': old},
                         new_tree(**{'tatai/core/extra.py': 'def fresh():\n    return 2\n'}), explained)
        self.assertEqual(report['issues'], [])

    def test_top_level_statements_need_an_explanation(self):
        server = NEW_SERVER.replace('from tatai.core.uploads import prune\n',
                                    'import sys\nsys.path.insert(1, "/root")\nfrom tatai.core.uploads import prune\n')
        report = analyse({'scripts/server.py': OLD_SERVER}, new_tree(**{'scripts/server.py': server}))
        self.assertEqual(report['statements'], [{'module': 'server', 'change': 'added',
                                                 'text': "sys.path.insert(1, '/root')"}])
        self.assertEqual(report['issues'], ['顶层语句新增：server'])
        explained = dict(MAPPING, explained=[{'statement': 'server', 'contains': 'sys.path.insert', 'reason': 'boot'}])
        report = analyse({'scripts/server.py': OLD_SERVER}, new_tree(**{'scripts/server.py': server}), explained)
        self.assertEqual(report['issues'], [])

    def test_statements_are_compared_after_the_mapping(self):
        old = OLD_SERVER + "RUNTIME = {}\nRUNTIME['data_dir'] = str(DATA_DIR)\n"
        new = NEW_SERVER.replace('from tatai.core.uploads import prune\n',
                                 'from tatai.core.uploads import prune\nfrom tatai import paths\n')
        new += "RUNTIME = {}\nRUNTIME['data_dir'] = str(paths.DATA_DIR)\n"
        report = analyse({'scripts/server.py': old}, new_tree(**{'scripts/server.py': new}))
        self.assertEqual((report['statements'], report['issues']), ([], []))

    def test_a_method_moved_into_a_mixin(self):
        old = src('''
            class Handler(Base):
                kind = 'board'

                def get_health(self):
                    return {'ok': True}

                def do_GET(self):
                    return self.get_health()
            ''')
        new = src('''
            from routes import HealthRoutes


            class Handler(HealthRoutes, Base):
                kind = 'board'

                def do_GET(self):
                    return self.get_health()
            ''')
        routes = src('''
            class HealthRoutes:

                def get_health(self):
                    return {'ok': True}
            ''')
        base = 'class Base:\n    pass\n'
        old_tree = {'scripts/server.py': 'from base import Base\n' + old, 'scripts/base.py': base}
        new_tree_ = {'scripts/server.py': 'from base import Base\n' + new, 'scripts/base.py': base,
                     'scripts/routes.py': routes}
        report = analyse(old_tree, new_tree_, {})
        moved = item(report, 'server:Handler.get_health')
        self.assertEqual((moved['new'], moved['status']), ('routes:HealthRoutes.get_health', 'identical'))
        shell = item(report, 'server:Handler')
        self.assertEqual(shell['status'], 'other')
        report = analyse(old_tree, new_tree_, {'explained': [{'def': 'server:Handler', 'reason': 'mixin bases'}]})
        self.assertEqual(report['issues'], [])


class ModuleMoveTest(unittest.TestCase):
    OLD = {'scripts/claude_sessions.py': 'def main():\n    return 1\n\n\ndef find(native):\n    return native\n',
           'scripts/hook.py': 'def main():\n    return 2\n',
           'scripts/server.py': src('''
               import claude_sessions


               def lookup(native):
                   return claude_sessions.find(native)


               def lazy(native):
                   import claude_sessions as sessions
                   from claude_sessions import find
                   return sessions.find(native) or find(native)
               ''')}
    NEW = {'scripts/hook.py': 'def main():\n    return 2\n',
           'tatai/__init__.py': '', 'tatai/hosts/__init__.py': '', 'tatai/hosts/claude/__init__.py': '',
           'tatai/hosts/claude/sessions.py': 'def main():\n    return 1\n\n\ndef find(native):\n    return native\n',
           'scripts/server.py': src('''
               from tatai.hosts.claude import sessions as claude_sessions


               def lookup(native):
                   return claude_sessions.find(native)


               def lazy(native):
                   from tatai.hosts.claude import sessions as sessions
                   from tatai.hosts.claude.sessions import find
                   return sessions.find(native) or find(native)
               ''')}
    MAP = {'module_moves': {'claude_sessions': 'tatai.hosts.claude.sessions'}}

    def test_a_whole_module_moved_with_its_lazy_imports(self):
        report = analyse(self.OLD, self.NEW, self.MAP)
        self.assertEqual(item(report, 'claude_sessions:main')['new'], 'tatai.hosts.claude.sessions:main')
        self.assertEqual(item(report, 'claude_sessions:find')['status'], 'identical')
        self.assertEqual(item(report, 'server:lazy')['status'], 'renamed')
        self.assertEqual(report['issues'], [])

    def test_without_the_module_move_the_new_bindings_are_reported(self):
        report = analyse(self.OLD, self.NEW, {})
        self.assertEqual(item(report, 'server:lookup')['status'], 'other')
        self.assertIn('server:lookup → server:lookup', report['issues'])


class FragmentTest(unittest.TestCase):
    OLD = src('''
        import time


        def launch(board, session_id, spec):
            provider = spec['provider']
            started = time.time()
            if provider == 'codex':
                board.log(session_id, started)
                return 'codex'
            if provider == 'claude':
                board.log(session_id, 0)
                return 'claude'
            raise ValueError(provider)
        ''')
    NEW = src('''
        import time
        from codex_launch import launch_codex


        def launch(board, session_id, spec):
            provider = spec['provider']
            started = time.time()
            if provider == 'codex':
                return launch_codex(board, session_id, started=started)
            if provider == 'claude':
                board.log(session_id, 0)
                return 'claude'
            raise ValueError(provider)
        ''')
    CODEX = src('''
        def launch_codex(board, session_id, *, started):
            """The Codex branch of launch()."""
            board.log(session_id, started)
            return 'codex'
        ''')
    MAP = {'fragments': [{'old': 'server:launch', 'test': "provider == 'codex'", 'new': 'codex_launch:launch_codex'}],
           'explained': [{'def': 'server:launch', 'reason': 'the codex branch now calls launch_codex'}]}

    def report(self, codex):
        return analyse({'scripts/server.py': self.OLD},
                       {'scripts/server.py': self.NEW, 'scripts/codex_launch.py': codex}, self.MAP)

    def test_a_branch_moved_verbatim_into_a_function(self):
        report = self.report(self.CODEX)
        self.assertEqual(item(report, "server:launch [if provider == 'codex']")['status'], 'identical')
        self.assertEqual(report['issues'], [])

    def test_a_changed_branch_body(self):
        report = self.report(self.CODEX.replace("return 'codex'", "return 'Codex'"))
        self.assertEqual(item(report, "server:launch [if provider == 'codex']")['status'], 'other')

    def test_a_branch_local_that_is_not_passed_in(self):
        report = self.report(self.CODEX.replace(', *, started', ''))
        entry = item(report, "server:launch [if provider == 'codex']")
        self.assertEqual(entry['status'], 'other')
        self.assertTrue(any(problem.startswith('started ') for problem in entry['problems']), entry['problems'])

    def test_the_parameters_an_extracted_branch_needs(self):
        revision = vm.Revision('old', {'scripts/server.py': self.OLD})
        self.assertEqual(vm.fragment_params(revision, 'server:launch', "provider == 'codex'"),
                         ['board', 'session_id', 'started'])


class TailChainFragmentTest(unittest.TestCase):
    """Branches of an if/elif chain that ends the function may fall off the end: that is a bare return."""
    OLD = src('''
        def do_get(handler, path):
            if not handler.ok():
                handler.fail(403)
                return
            if path == '/a':
                handler.send('a')
            elif path == '/b':
                if handler.busy():
                    handler.fail(503)
                    return
                handler.send('b')
            else:
                handler.fail(404)
        ''')
    NEW = src('''
        from routes import route


        def do_get(handler, path):
            if not handler.ok():
                handler.fail(403)
                return
            route(handler, path)
        ''')
    ROUTES = src('''
        def get_a(handler, path):
            handler.send('a')


        def get_b(handler, path):
            if handler.busy():
                handler.fail(503)
                return
            handler.send('b')


        def route(handler, path):
            for test, target in ((lambda p: p == '/a', get_a), (lambda p: p == '/b', get_b)):
                if test(path):
                    target(handler, path)
                    return
            handler.fail(404)
        ''')
    MAP = {'fragments': [{'old': 'server:do_get', 'test': "path == '/a'", 'new': 'routes:get_a'},
                         {'old': 'server:do_get', 'test': "path == '/b'", 'new': 'routes:get_b'}],
           'explained': [{'def': 'server:do_get', 'reason': 'the chain became a route table'}]}

    def report(self, old=None, routes=None):
        return analyse({'scripts/server.py': old or self.OLD},
                       {'scripts/server.py': self.NEW, 'scripts/routes.py': routes or self.ROUTES}, self.MAP)

    def test_branches_that_fall_off_the_end_of_the_function_are_extracted_cleanly(self):
        report = self.report()
        for test in ("path == '/a'", "path == '/b'"):
            entry = item(report, f'server:do_get [if {test}]')
            self.assertEqual((entry['status'], entry['problems']), ('identical', []), test)
        self.assertEqual(report['issues'], [])

    def test_code_after_the_chain_makes_falling_through_unsafe(self):
        old = self.OLD + '    handler.log(path)\n'
        entry = item(self.report(old=old), "server:do_get [if path == '/a']")
        self.assertEqual(entry['status'], 'other')
        self.assertTrue(any('不以 return/raise 结束' in p for p in entry['problems']), entry['problems'])

    def test_a_chain_followed_by_a_return_still_needs_the_branch_to_end(self):
        old = self.OLD + '    return\n'
        entry = item(self.report(old=old), "server:do_get [if path == '/a']")
        self.assertEqual(entry['status'], 'other')

    def test_a_valued_return_inside_a_falling_branch_needs_a_person(self):
        old = self.OLD.replace("            handler.fail(503)\n            return\n",
                               "            handler.fail(503)\n            return 'busy'\n")
        routes = self.ROUTES.replace("        handler.fail(503)\n        return\n",
                                     "        handler.fail(503)\n        return 'busy'\n")
        entry = item(self.report(old=old, routes=routes), "server:do_get [if path == '/b']")
        self.assertEqual(entry['status'], 'other')
        self.assertTrue(any('带值的 return' in p for p in entry['problems']), entry['problems'])

    def test_returns_of_nested_functions_do_not_count(self):
        old = self.OLD.replace("        handler.send('a')\n",
                               "        handler.send('a', key=lambda item: item)\n")
        routes = self.ROUTES.replace("    handler.send('a')\n", "    handler.send('a', key=lambda item: item)\n")
        entry = item(self.report(old=old, routes=routes), "server:do_get [if path == '/a']")
        self.assertEqual((entry['status'], entry['problems']), ('identical', []))
        outer = ast.parse('def g():\n    def f():\n        return 1\n    return\n').body[0]
        nested = vm._own_returns(outer.body)
        self.assertEqual([r.value for r in nested], [None])


class CommandLineTest(unittest.TestCase):
    def git(self, *args):
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=verify', '-c', 'user.email=verify@example.invalid',
                        '-c', 'commit.gpgsign=false', *args], check=True, capture_output=True)

    def commit(self, files, message):
        for path, text in files.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.git('add', '-A')
        self.git('commit', '-q', '-m', message)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.git('init', '-q')
        self.commit({'scripts/server.py': OLD_SERVER}, 'old')
        self.mapping = self.repo / 'map.json'
        self.mapping.write_text(json.dumps(MAPPING))

    def run_tool(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = vm.main(['--repo', str(self.repo), '--map', str(self.mapping), *args])
        return code, output.getvalue()

    def test_reports_a_clean_range_and_fails_on_a_hidden_change(self):
        self.commit(new_tree(), 'move')
        code, output = self.run_tool('HEAD~1..HEAD')
        self.assertEqual(code, 0, output)
        self.assertIn('[改名] 函数 server:prune → tatai.core.uploads:prune（UPLOADS_DIR → paths.UPLOADS_DIR ×1）', output)
        self.assertIn('未解释的问题    0', output)
        self.commit({'tatai/core/uploads.py': NEW_UPLOADS.replace('> 86400', '< 86400')}, 'sneaky')
        code, output = self.run_tool('--brief', 'HEAD~2', 'HEAD')
        self.assertEqual(code, 1, output)
        self.assertIn('-        if now - path.stat().st_mtime > 86400:', output)
        self.assertIn('+        if now - path.stat().st_mtime < 86400:', output)
        code, output = self.run_tool('--json', 'HEAD~2..HEAD')
        self.assertEqual(json.loads(output)['issues'], ['server:prune → tatai.core.uploads:prune'])


if __name__ == '__main__':
    unittest.main()
