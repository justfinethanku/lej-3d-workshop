"""Release boundaries, using synthetic files in isolated temporary directories."""
import contextlib
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock
import zipfile


SPEC = importlib.util.spec_from_file_location(
    'workshop_package', Path(__file__).resolve().parents[1] / 'scripts/package.py')
package = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(package)


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'repo'
        self.skill = self.root / 'skill/lej-3d-workshop'
        self.skill.mkdir(parents=True)
        self.files = {
            'VERSION': b'0.1.0\n',
            'LICENSE': b'Synthetic license\n',
            'skill/lej-3d-workshop/SKILL.md': (
                b'<!-- USER_CONFIG_START -->\nexample\n<!-- USER_CONFIG_END -->\n'
                b'[Reference](references/setup.md)\n'),
            'skill/lej-3d-workshop/references/setup.md': b'Synthetic reference\n',
        }
        for name, data in self.files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.outside = Path(self.temp.name) / 'outside.txt'
        self.outside.write_bytes(b'Nonsecret outside-tree control\n')
        self.original_outside = self.outside.read_bytes()

    def build(self):
        with contextlib.redirect_stdout(io.StringIO()):
            package.build(self.root)
        return self.root / 'dist/lej-3d-workshop-v0.1.0.zip'

    def test_complete_deterministic_archive_and_checksum(self):
        for name in ('.private', '__pycache__/cache.pyc',
                     'cadquery-verification/run.json'):
            path = self.skill / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'Excluded fixture')
        archive = self.build()
        first = archive.read_bytes()
        with zipfile.ZipFile(archive) as bundle:
            expected = {
                'lej-3d-workshop/' + name.removeprefix('skill/lej-3d-workshop/'): data
                for name, data in self.files.items()
            }
            self.assertEqual(set(bundle.namelist()), set(expected))
            for name, data in expected.items():
                self.assertEqual(bundle.read(name), data)
        self.assertEqual(
            (archive.parent / 'SHA256SUMS').read_text(),
            f'{hashlib.sha256(first).hexdigest()}  {archive.name}\n')
        self.assertEqual(self.build().read_bytes(), first)

    def check_archive_recovery(self, replacement, error):
        member = 'lej-3d-workshop/references/setup.md'
        write = zipfile.ZipFile.writestr

        def faulty_write(bundle, entry, data, *args, **kwargs):
            if getattr(entry, 'filename', entry) == member:
                if replacement is None:
                    return
                data = replacement
            return write(bundle, entry, data, *args, **kwargs)

        sums = self.root / 'dist/SHA256SUMS'
        with mock.patch.object(zipfile.ZipFile, 'writestr', faulty_write):
            with self.assertRaisesRegex(ValueError, error):
                self.build()
        self.assertFalse(sums.exists())

        archive = self.build()
        with zipfile.ZipFile(archive) as bundle:
            self.assertEqual(bundle.read(member), self.files['skill/' + member])
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(sums.read_text(), f'{digest}  {archive.name}\n')

    def test_missing_entry_blocks_checksum_until_retry(self):
        self.check_archive_recovery(None, 'Archive entry list differs')

    def test_changed_bytes_block_checksum_until_retry(self):
        original = self.files['skill/lej-3d-workshop/references/setup.md']
        self.check_archive_recovery(original[::-1], 'Archive content differs')

    def check_interrupted_rebuild(self, fault):
        archive = self.build()
        sums = archive.with_name('SHA256SUMS')
        archive.chmod(0o640)
        sums.chmod(0o604)
        previous = {path: path.read_bytes() for path in (archive, sums)}
        (self.skill / 'references/setup.md').write_bytes(b'Updated reference\n')

        with fault, self.assertRaisesRegex(InterruptedError, 'interrupted'):
            self.build()
        self.assertEqual(set(archive.parent.iterdir()), set(previous))
        for path, data in previous.items():
            with self.subTest(output=path.name):
                self.assertEqual(path.read_bytes(), data)

        self.build()
        with zipfile.ZipFile(archive) as bundle:
            self.assertEqual(bundle.read('lej-3d-workshop/references/setup.md'),
                             b'Updated reference\n')
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(sums.read_text(), f'{digest}  {archive.name}\n')
        self.assertEqual(archive.stat().st_mode & 0o777, 0o640)
        self.assertEqual(sums.stat().st_mode & 0o777, 0o604)

    def test_interrupted_zip_write_preserves_previous_pair(self):
        self.check_interrupted_rebuild(mock.patch.object(
            zipfile.ZipFile, 'writestr', side_effect=InterruptedError('interrupted ZIP write')))

    def test_partial_manifest_write_preserves_previous_pair(self):
        def partial_write(path, text):
            path.write_bytes(text[:7].encode())
            raise InterruptedError('interrupted manifest write')

        self.check_interrupted_rebuild(mock.patch.object(Path, 'write_text', partial_write))

    def manifest_replace_fault(self, other_writer=None):
        replace = Path.replace

        def interrupt(source, target):
            if target != self.root / 'dist/SHA256SUMS':
                return replace(source, target)
            archive = target.with_name('lej-3d-workshop-v0.1.0.zip')
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            self.assertEqual(source.read_text(), f'{digest}  {archive.name}\n')
            if target.exists():
                self.assertNotEqual(target.read_bytes(), source.read_bytes())
            if other_writer:
                other_writer(archive)
            raise InterruptedError('interrupted manifest replace')

        return mock.patch.object(Path, 'replace', interrupt)

    def test_manifest_replace_failure_restores_previous_pair(self):
        self.check_interrupted_rebuild(self.manifest_replace_fault())

    def test_interrupt_on_either_side_of_the_checksum_rename(self):
        replace = Path.replace
        for point in ('zip moved', 'before sums', 'sums moved'):
            with self.subTest(point=point):
                archive = self.build()
                sums = archive.with_name('SHA256SUMS')
                old = archive.read_bytes(), sums.read_bytes()
                (self.skill / 'references/setup.md').write_text(point)

                def interrupt(source, target):
                    if point == 'before sums' and target == sums:
                        raise KeyboardInterrupt
                    result = replace(source, target)
                    if point == 'zip moved' and target == archive and source.name == archive.name:
                        raise KeyboardInterrupt
                    if point == 'sums moved' and target == sums:
                        raise OSError('checksum rename completed')
                    return result

                error = OSError if point == 'sums moved' else KeyboardInterrupt
                with mock.patch.object(Path, 'replace', interrupt), self.assertRaises(error):
                    self.build()
                if point == 'sums moved':
                    self.assertNotEqual(archive.read_bytes(), old[0])
                else:
                    self.assertEqual((archive.read_bytes(), sums.read_bytes()), old)
                digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                self.assertEqual(sums.read_text(), f'{digest}  {archive.name}\n')
                self.assertEqual(set(archive.parent.iterdir()), {archive, sums})

    def test_interrupt_after_lock_creation_allows_retry(self):
        link = Path.hardlink_to
        lock = self.root / 'dist/.package.lock'

        def interrupt(path, source):
            link(path, source)
            if path == lock:
                raise KeyboardInterrupt

        with mock.patch.object(Path, 'hardlink_to', interrupt), self.assertRaises(KeyboardInterrupt):
            self.build()
        self.assertEqual(list(lock.parent.iterdir()), [])
        self.assertTrue(self.build().is_file())

    def test_invalid_version_keeps_previous_release(self):
        archive = self.build()
        sums = archive.with_name('SHA256SUMS')
        old = archive.read_bytes(), sums.read_bytes()
        for version in ('0.2', 'v0.2.0', '0.2.0-rc1', '0.2.x'):
            (self.root / 'VERSION').write_text(version + '\n')
            with self.assertRaisesRegex(ValueError, 'VERSION', msg=version):
                self.build()
            self.assertEqual(set(archive.parent.iterdir()), {archive, sums}, version)
            self.assertEqual((archive.read_bytes(), sums.read_bytes()), old, version)

    def test_interrupted_version_change_keeps_previous_release(self):
        original = self.build()
        sums = original.with_name('SHA256SUMS')
        old = original.read_bytes(), sums.read_bytes()
        (self.root / 'VERSION').write_bytes(b'0.2.0\n')
        updated = original.with_name('lej-3d-workshop-v0.2.0.zip')
        replace = Path.replace

        def interrupt(source, target):
            if target == sums:
                raise KeyboardInterrupt
            return replace(source, target)

        with mock.patch.object(Path, 'replace', interrupt), self.assertRaises(KeyboardInterrupt):
            self.build()
        self.assertEqual(set(original.parent.iterdir()), {original, sums})
        self.assertEqual((original.read_bytes(), sums.read_bytes()), old)
        self.build()
        digest = hashlib.sha256(updated.read_bytes()).hexdigest()
        self.assertEqual(sums.read_text(), f'{digest}  {updated.name}\n')
        self.assertEqual(original.read_bytes(), old[0])

    def test_completed_undo_does_not_leave_a_busy_lock(self):
        for same_version in (True, False):
            with self.subTest(same_version=same_version):
                out = self.root / ('same' if same_version else 'bump')
                out.mkdir()
                old = out / 'v1.zip'
                archive = old if same_version else out / 'v2.zip'
                sums = out / 'SHA256SUMS'
                old.write_bytes(b'prior archive')
                sums.write_bytes(b'prior checksum')
                prior = {path: path.read_bytes() for path in out.iterdir()}
                replace, unlink = Path.replace, Path.unlink

                def fault(path, to):
                    if to == sums:
                        raise OSError('checksum failed')
                    result = replace(path, to)
                    if path.name == 'previous.zip':
                        raise KeyboardInterrupt('undo completed')
                    return result

                def withdraw(path, *args, **kwargs):
                    result = unlink(path, *args, **kwargs)
                    if path == archive:
                        raise KeyboardInterrupt('undo completed')
                    return result

                def attempt():
                    with contextlib.ExitStack() as cleanup:
                        stage = Path(tempfile.mkdtemp(dir=out))
                        cleanup.callback(shutil.rmtree, stage)
                        staged, manifest = stage / archive.name, stage / sums.name
                        staged.write_bytes(b'new archive')
                        manifest.write_bytes(b'new checksum')
                        package.publish(staged, manifest, archive, sums, cleanup)

                with mock.patch.object(Path, 'replace', fault), mock.patch.object(Path, 'unlink', withdraw):
                    with self.assertRaisesRegex(KeyboardInterrupt, 'undo completed'):
                        attempt()
                self.assertEqual(set(out.iterdir()), set(prior))
                for path, data in prior.items():
                    self.assertEqual(path.read_bytes(), data)
                attempt()
                self.assertEqual(archive.read_bytes(), b'new archive')
                self.assertEqual(sums.read_bytes(), b'new checksum')

    def test_ctrl_c_during_unlock_allows_an_immediate_retry(self):
        lock = self.root / 'dist/.package.lock'
        lstat = Path.lstat
        interrupted = False

        def interrupt_once(path, *args, **kwargs):
            nonlocal interrupted
            result = lstat(path, *args, **kwargs)
            if path == lock and not interrupted:
                interrupted = True
                raise KeyboardInterrupt
            return result

        with mock.patch.object(Path, 'lstat', interrupt_once), self.assertRaises(KeyboardInterrupt):
            self.build()
        self.assertFalse(lock.exists())
        sums = lock.with_name('SHA256SUMS')
        committed = sums.read_bytes()
        archive = self.build()
        self.assertEqual(sums.read_bytes(), committed)
        self.assertEqual(sums.read_text(), f'{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n')
        self.assertFalse(lock.exists())

    def test_ctrl_c_after_unlock_keeps_the_next_writer_claim(self):
        lock = self.root / 'dist/.package.lock'
        unlink = Path.unlink

        handed_off = False

        def handoff(path, *args, **kwargs):
            nonlocal handed_off
            result = unlink(path, *args, **kwargs)
            if path == lock and not handed_off:
                handed_off = True
                self.assertTrue(next(lock.parent.glob('*/.package.owner')).is_file())
                lock.write_bytes(b'next writer')
                raise KeyboardInterrupt
            return result

        with mock.patch.object(Path, 'unlink', handoff), self.assertRaises(KeyboardInterrupt):
            self.build()
        self.assertEqual(lock.read_bytes(), b'next writer')
        with self.assertRaises(FileExistsError):
            self.build()
        self.assertEqual(lock.read_bytes(), b'next writer')

    def test_failed_rollback_preserves_the_prior_zip_and_blocks_retry(self):
        archive = self.build()
        sums = archive.with_name('SHA256SUMS')
        old = archive.read_bytes(), sums.read_bytes()
        (self.skill / 'references/setup.md').write_bytes(b'changed')
        replace = Path.replace

        def fail(source, target):
            if target == sums or source.name == 'previous.zip':
                raise OSError('rename failed')
            return replace(source, target)

        with mock.patch.object(Path, 'replace', fail), self.assertRaises((OSError, RuntimeError)) as failure:
            self.build()
        backups = list(archive.parent.glob('*/previous.zip'))
        self.assertEqual(len(backups), 1)
        lock = archive.with_name('.package.lock')
        error = failure.exception
        message = ' '.join(getattr(error, '__notes__', [str(error)]))
        self.assertIn(str(lock), message)
        self.assertIn(str(backups[0].parent), message)
        self.assertEqual((backups[0].read_bytes(), sums.read_bytes()), old)
        with self.assertRaises(FileExistsError):
            self.build()
        self.assertTrue(lock.samefile(archive))
        self.assertEqual(backups[0].read_bytes(), old[0])

    def test_manifest_replace_failure_undoes_first_publication(self):
        with self.manifest_replace_fault(), self.assertRaisesRegex(InterruptedError, 'interrupted'):
            self.build()
        self.assertEqual(list((self.root / 'dist').iterdir()), [])
        archive = self.build()
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(archive.with_name('SHA256SUMS').read_text(), f'{digest}  {archive.name}\n')

    def test_rollback_skips_replaced_or_edited_archive(self):
        archive = self.root / 'dist/lej-3d-workshop-v0.1.0.zip'
        other = self.root / 'other.zip'
        other.write_bytes(b'another writer')
        for write, expected in (
            (other.replace, b'another writer'),
            (lambda path: path.write_bytes(b'edited in place'), b'edited in place'),
        ):
            with self.subTest(expected=expected):
                with self.manifest_replace_fault(write), self.assertRaises(InterruptedError):
                    self.build()
                self.assertEqual(archive.read_bytes(), expected)

    def test_output_directories_block_both_replaces(self):
        output = self.root / 'dist'
        for name in ('SHA256SUMS', 'lej-3d-workshop-v0.1.0.zip'):
            with self.subTest(name=name):
                directory = output / name
                directory.mkdir(parents=True)
                with mock.patch.object(Path, 'replace') as replace:
                    with self.assertRaises(IsADirectoryError):
                        self.build()
                replace.assert_not_called()
                self.assertEqual(list(output.iterdir()), [directory])
                directory.rmdir()

    def test_busy_publisher_keeps_its_claim(self):
        claim = self.root / 'dist/.package.lock'
        claim.parent.mkdir()
        claim.write_bytes(b'busy')
        with self.assertRaises(FileExistsError):
            self.build()
        self.assertEqual(list(claim.parent.iterdir()), [claim])
        self.assertEqual(claim.read_bytes(), b'busy')

    def test_links_resolve_against_complete_installed_release(self):
        (self.skill / 'README.md').write_text('[License](LICENSE) [Version](VERSION)\n')
        (self.skill / 'references/setup.md').write_text(
            '[License](../LICENSE#terms) [Entry](../SKILL.md)\n')
        archive = self.build()
        with zipfile.ZipFile(archive) as bundle:
            self.assertEqual(bundle.read('lej-3d-workshop/LICENSE'), self.files['LICENSE'])
            self.assertEqual(bundle.read('lej-3d-workshop/VERSION'), self.files['VERSION'])

    def test_excluded_directories_are_not_enumerated(self):
        original_scandir = os.scandir
        for relative in ('.venv', '__pycache__', 'cadquery-verification',
                         'references/.cache', 'references/cadquery-verification'):
            with self.subTest(directory=relative):
                excluded = self.skill / relative
                child = excluded / 'nested/generated.stl'
                child.parent.mkdir(parents=True)
                child.write_bytes(b'Excluded synthetic mesh\n')
                visited = []

                def scandir(path):
                    if not isinstance(path, int):
                        visited.append(Path(path))
                    return original_scandir(path)

                try:
                    with mock.patch('os.scandir', scandir):
                        archive = self.build()
                    self.assertNotIn(excluded, visited)
                    self.assertIn(self.skill / 'references', visited)
                    with zipfile.ZipFile(archive) as bundle:
                        self.assertEqual(len(bundle.namelist()), len(self.files))
                finally:
                    shutil.rmtree(excluded)

    def check_scan_failure(self, *, rebuild):
        member = 'lej-3d-workshop/assets/meshes/calibration.stl'
        mesh = self.root / 'skill' / member
        mesh.parent.mkdir(parents=True)
        excluded = self.skill / 'assets/cadquery-verification'
        excluded.mkdir()
        output = self.root / 'dist'
        if rebuild:
            mesh.write_bytes(b'original mesh\n')
            archive = self.build()
            with zipfile.ZipFile(archive) as bundle:
                self.assertEqual(bundle.read(member), mesh.read_bytes())
            previous = {path: path.read_bytes() for path in output.iterdir()}

        mesh.write_bytes(b'updated mesh\n')
        original_scandir = os.scandir
        blocked = True

        def scandir(path):
            if not isinstance(path, int):
                directory = Path(path)
                self.assertNotEqual(directory, excluded)
                if blocked and directory == mesh.parent:
                    raise PermissionError('cannot scan maintained meshes')
            return original_scandir(path)

        with mock.patch('os.scandir', scandir):
            with self.assertRaisesRegex(PermissionError, 'cannot scan maintained meshes'):
                self.build()
            if rebuild:
                self.assertEqual({path: path.read_bytes() for path in output.iterdir()}, previous)
            else:
                self.assertFalse(output.exists())

            blocked = False
            archive = self.build()

        with zipfile.ZipFile(archive) as bundle:
            self.assertEqual(bundle.read(member), mesh.read_bytes())
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(archive.with_name('SHA256SUMS').read_text(), f'{digest}  {archive.name}\n')

    def test_scan_failure_preserves_previous_pair_until_retry(self):
        self.check_scan_failure(rebuild=True)

    def test_scan_failure_prevents_first_release_until_retry(self):
        self.check_scan_failure(rebuild=False)

    def test_vanished_file_preserves_previous_pair_until_retry(self):
        member = 'lej-3d-workshop/references/sample.stl'
        mesh = self.root / 'skill' / member
        mesh.write_bytes(b'original mesh\n')
        archive = self.build()
        with zipfile.ZipFile(archive) as bundle:
            self.assertEqual(bundle.read(member), mesh.read_bytes())
        previous = {path: path.read_bytes() for path in archive.parent.iterdir()}
        walk = os.walk

        def remove_after_listing(*args, **kwargs):
            for directory, dirs, files in walk(*args, **kwargs):
                if Path(directory) == mesh.parent:
                    self.assertIn(mesh.name, files)
                    mesh.unlink()
                yield directory, dirs, files

        with mock.patch('os.walk', remove_after_listing):
            with self.assertRaises(FileNotFoundError) as error:
                self.build()
        self.assertEqual(Path(error.exception.filename), mesh)
        self.assertEqual({path: path.read_bytes() for path in archive.parent.iterdir()}, previous)

        mesh.write_bytes(b'restored mesh\n')
        with zipfile.ZipFile(self.build()) as bundle:
            self.assertEqual(bundle.read(member), mesh.read_bytes())
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(archive.with_name('SHA256SUMS').read_text(), f'{digest}  {archive.name}\n')

    def test_deep_maintained_files_survive_pruning(self):
        relative = 'assets/meshes.pyc/nested/reference.stl'
        mesh = self.skill / relative
        mesh.parent.mkdir(parents=True)
        mesh.write_bytes(b'Maintained synthetic mesh\n')
        (self.skill / 'README.md').write_text(f'[Mesh]({relative})\n')
        with zipfile.ZipFile(self.build()) as bundle:
            self.assertEqual(bundle.read('lej-3d-workshop/' + relative), mesh.read_bytes())

    def test_duplicate_metadata_paths_fail_without_silently_replacing_bytes(self):
        for name in ('LICENSE', 'VERSION'):
            with self.subTest(name=name):
                duplicate = self.skill / name
                duplicate.write_bytes(b'Distinct maintained skill bytes\n')
                try:
                    with self.assertRaisesRegex(ValueError, 'Duplicate release path'):
                        self.build()
                    self.assertFalse((self.root / 'dist').exists())
                    self.assertEqual(duplicate.read_bytes(), b'Distinct maintained skill bytes\n')
                finally:
                    duplicate.unlink()

    def test_invalid_user_config_preserves_previous_pair_until_retry(self):
        archive = self.build()
        sums = archive.with_name('SHA256SUMS')
        previous = {path: path.read_bytes() for path in (archive, sums)}
        skill = self.skill / 'SKILL.md'
        start = b'<!-- USER_CONFIG_START -->\r\n'
        end = b'<!-- USER_CONFIG_END -->\r\n'
        config = b'Nozzle diameter 0.6 mm\r\n'
        updated = start + config + end

        for case, data, error in (
            ('no markers', config, 'Expected exactly one'),
            ('missing start', config + end, 'USER_CONFIG_START'),
            ('missing end', start + config, 'USER_CONFIG_END'),
            ('reversed', end + config + start, 'reversed'),
            ('duplicate start', start + updated, 'USER_CONFIG_START'),
            ('duplicate end', updated + end, 'USER_CONFIG_END'),
            ('two blocks', updated * 2, 'Expected exactly one'),
        ):
            with self.subTest(case=case):
                skill.write_bytes(data)
                with self.assertRaisesRegex(ValueError, error):
                    self.build()
                self.assertEqual({p: p.read_bytes() for p in archive.parent.iterdir()}, previous)

        skill.write_bytes(updated)
        with zipfile.ZipFile(self.build()) as bundle:
            self.assertEqual(bundle.read('lej-3d-workshop/SKILL.md'), updated)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(sums.read_text(), f'{digest}  {archive.name}\n')

    def test_missing_excluded_and_outside_links_fail_before_writing(self):
        excluded = self.skill / '.private'
        excluded.write_bytes(b'Not distributable\n')
        for target in ('missing.md', '.private', '../../outside.txt', '/LICENSE'):
            with self.subTest(target=target):
                (self.skill / 'README.md').write_text(f'[Invalid]({target})\n')
                with self.assertRaisesRegex(ValueError, 'Linked file is missing or not packaged'):
                    self.build()
                self.assertFalse((self.root / 'dist').exists())

    def test_symlinked_input_files_fail_before_creating_artifacts(self):
        for name in self.files:
            with self.subTest(name=name):
                path = self.root / name
                path.unlink()
                self.outside.write_bytes(self.files[name])
                path.symlink_to(self.outside)
                try:
                    with self.assertRaisesRegex(ValueError, 'Symlink'):
                        self.build()
                    self.assertFalse((self.root / 'dist').exists())
                    self.assertEqual(self.outside.read_bytes(), self.files[name])
                finally:
                    path.unlink()
                    path.write_bytes(self.files[name])
                    shutil.rmtree(self.root / 'dist', ignore_errors=True)

    def test_symlinked_skill_directories_fail(self):
        for relative in ('skill', 'skill/lej-3d-workshop',
                         'skill/lej-3d-workshop/references'):
            with self.subTest(path=relative):
                path = self.root / relative
                moved = Path(self.temp.name) / 'moved'
                path.rename(moved)
                path.symlink_to(moved, target_is_directory=True)
                try:
                    with self.assertRaisesRegex(ValueError, 'Symlink'):
                        self.build()
                    self.assertFalse((self.root / 'dist').exists())
                finally:
                    path.unlink()
                    moved.rename(path)
                    shutil.rmtree(self.root / 'dist', ignore_errors=True)

    def test_symlinked_outputs_preserve_external_files(self):
        output = self.root / 'dist'
        output.mkdir()
        for name in ('lej-3d-workshop-v0.1.0.zip', 'SHA256SUMS'):
            with self.subTest(name=name):
                target = output / name
                target.symlink_to(self.outside)
                try:
                    with self.assertRaisesRegex(ValueError, 'Symlink'):
                        self.build()
                    self.assertEqual(self.outside.read_bytes(), self.original_outside)
                    self.assertEqual(list(output.iterdir()), [target])
                finally:
                    for generated in output.iterdir():
                        generated.unlink()
                    self.outside.write_bytes(self.original_outside)

    def test_symlinked_output_directory_is_untouched(self):
        external_dir = Path(self.temp.name) / 'external-output'
        external_dir.mkdir()
        (self.root / 'dist').symlink_to(external_dir, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Symlink'):
            self.build()
        self.assertEqual(list(external_dir.iterdir()), [])

    def test_dangling_output_symlink_does_not_create_external_file(self):
        output = self.root / 'dist'
        output.mkdir()
        missing = Path(self.temp.name) / 'missing.txt'
        (output / 'SHA256SUMS').symlink_to(missing)
        with self.assertRaisesRegex(ValueError, 'Symlink'):
            self.build()
        self.assertFalse(missing.exists())
        self.assertFalse((output / 'lej-3d-workshop-v0.1.0.zip').exists())


if __name__ == '__main__':
    unittest.main()
