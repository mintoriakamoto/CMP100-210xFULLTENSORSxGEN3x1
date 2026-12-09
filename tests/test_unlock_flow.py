#!/usr/bin/env python3
"""Hardware-free tests for sbin/cmp100-unlock.

Every command that touches drivers, firmware or MMIO is replaced by a bash
function; sysfs/proc/firmware paths are redirected into a temp tree. The mock
models control flow only: tensor 0x999 -> 0x888 after a nouveau bind with the
hook armed and the tensor payload staged, link Gen1 -> Gen2 after CHANGE_SPEED.
Run: python3 -m unittest -v tests/test_unlock_flow.py
"""
import hashlib
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = (ROOT / 'sbin' / 'cmp100-unlock').read_text()
MOCKS = (ROOT / 'tests' / 'mocks.sh').read_text()


def snapshot(root, skip=()):
    """Every path under root -> its content, symlink target or 'dir', plus mode bits.

    Two equal snapshots mean nothing under root was created, removed, rewritten,
    relinked or chmod-ed. Used to prove a dry run writes nothing.
    """
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            f = Path(dirpath) / name
            rel = str(f.relative_to(root))
            if rel in skip:
                continue
            st = f.lstat()
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ('link', os.readlink(f))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ('dir', stat.S_IMODE(st.st_mode))
            else:
                out[rel] = ('file', stat.S_IMODE(st.st_mode), f.read_bytes())
    return out


def changed_paths(before, after):
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


class Flow(unittest.TestCase):
    def run_script(self, args=(), pre=None, env_extra=None):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)

            def put(rel, txt):
                f = p / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(txt)

            for bdf, bar in [('0000:01:00.0', '0x10000000'), ('0000:05:00.0', '0x20000000')]:
                put(f'sys/bus/pci/devices/{bdf}/vendor', '0x10de')
                put(f'sys/bus/pci/devices/{bdf}/device', '0x1df4')
                put(f'sys/bus/pci/devices/{bdf}/resource', f'{bar} 0 0\n')
                (p / f'sys/bus/pci/devices/{bdf}/driver').symlink_to('../../drivers/nvidia')
                put(f'regs/{bdf}/tensor', '0x00000999')
                put(f'regs/{bdf}/status', '0x10110142')
                put(f'regs/{bdf}/lnksta', '1')
                put(f'regs/{bdf}/xp', '0x08785800')
                put(f'regs/{bdf}/upstream', 'devices')  # parent_port() of a flat sandbox path
                put(f'sys/bus/pci/devices/{bdf}/reset', '')
            put('sys/bus/pci/drivers_autoprobe', '1')
            put('proc/modules', 'nvidia_uvm 1 0\nnvidia 1 0\n')
            put('proc/cmdline', 'quiet\n')
            put('proc/sys/kernel/random/boot_id', 'boot-1')
            put('dmesg', '')
            (p / 'run/lock').mkdir(parents=True)
            (p / 'sys/module').mkdir(parents=True)
            put('lib/firmware/nvidia/gv100/gr/fecs_sig.bin', 'STOCKFECS')
            put('lib/firmware/nvidia/gv100/acr/bl.bin', 'STOCKBL')
            put('lib/firmware/nvidia/gv100/acr/ucode_load.bin', 'STOCKUCODE')
            names = {
                'STOCK_FECS': ('var/lib/cmp100-unlock/stock/fecs_sig.bin', 'STOCKFECS'),
                'STOCK_BL': ('var/lib/cmp100-unlock/stock/bl.bin', 'STOCKBL'),
                'STOCK_UCODE': ('var/lib/cmp100-unlock/stock/ucode_load.bin', 'STOCKUCODE'),
                'CUSTOM_FECS': ('usr/lib/cmp100-unlock/payloads/fecs_sig.candidate-c-504.bin', 'CFECS'),
                'CUSTOM_BL': ('usr/lib/cmp100-unlock/payloads/bl.load-candidate-c.bin', 'CBL'),
                'CUSTOM_UCODE': ('usr/lib/cmp100-unlock/payloads/ucode_load.tensor-success-lsb-restore.bin', 'TENSORUCODE'),
                'PCIE_POLICY_UCODE': ('usr/lib/cmp100-unlock/payloads/ucode_load.pcie-policy-88610-1.bin', 'POLICYUCODE'),
                'PCIE_VECTOR_UCODE': ('usr/lib/cmp100-unlock/payloads/ucode_load.pcie-vector-8872c-6.bin', 'VECTORUCODE'),
                'HOOK': ('usr/lib/cmp100-unlock/gv100_nouveau_acr_hook.ko', 'HOOKKO'),
            }
            manifest = []
            for key, (rel, value) in names.items():
                put(rel, value)
                manifest.append(f'{key}_SHA={hashlib.sha256(value.encode()).hexdigest()}')
            put('var/lib/cmp100-unlock/manifest.env', '\n'.join(manifest) + '\n')
            if pre:
                pre(p, put)
            s = SCRIPT
            for prefix in ['/sys/', '/proc/', '/dev/dri/', '/dev/nvidia', '/lib/firmware/', '/var/lib/',
                           '/usr/lib/', '/var/log/', '/run/lock/', '/etc/cmp100']:
                s = s.replace(prefix, td + prefix)
            marker = "[[ $EUID -eq 0 ]] || die 'run as root'"
            assert marker in s
            s = s.replace(marker, MOCKS)
            put('script.sh', s)
            env = {k: v for k, v in os.environ.items() if not k.startswith('CMP100_')}
            env.update(SANDBOX=td, CMP100_BOOT_ID_FILE=td + '/proc/sys/kernel/random/boot_id',
                       TENSOR_SHA=hashlib.sha256(b'TENSORUCODE').hexdigest(),
                       POLICY_SHA=hashlib.sha256(b'POLICYUCODE').hexdigest(),
                       VECTOR_SHA=hashlib.sha256(b'VECTORUCODE').hexdigest())
            env.update(env_extra or {})
            # 'events' is the mocks' own call log, not something the script writes.
            before = snapshot(p, skip={'events'})
            r = subprocess.run(['bash', str(p / 'script.sh'), *args], env=env,
                               capture_output=True, text=True, timeout=30)
            changed = changed_paths(before, snapshot(p, skip={'events'}))
            events = (p / 'events').read_text() if (p / 'events').exists() else ''
            regs = {b: (p / f'regs/{b}/tensor').read_text() for b in ['0000:01:00.0', '0000:05:00.0']}
            fw = (p / 'lib/firmware/nvidia/gv100/acr/ucode_load.bin').read_text()
            autoprobe = (p / 'sys/bus/pci/drivers_autoprobe').read_text()
            marker_left = (p / 'var/lib/cmp100-unlock/in-progress').exists()
            return dict(rc=r.returncode, out=r.stdout + r.stderr, ev=events, regs=regs,
                        fw=fw, autoprobe=autoprobe, marker=marker_left, changed=changed)

    def test_full_unlock_two_cards(self):
        x = self.run_script()
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertEqual(x['regs']['0000:01:00.0'], '0x00000888')
        self.assertEqual(x['regs']['0000:05:00.0'], '0x00000888')
        self.assertEqual(x['fw'], 'STOCKUCODE', 'stock firmware must be restored')
        self.assertEqual(x['autoprobe'], '1')
        self.assertFalse(x['marker'])
        self.assertIn('modprobe --config /dev/null nouveau modeset=2 noaccel=1 runpm=0', x['ev'])
        self.assertEqual(x['ev'].count('insmod '), 2, 'tensor only; Gen3 needs no signed write')
        self.assertIn('Gen3 stage PASS', x['out'])
        self.assertIn('Gen3 held through Tensor stage', x['out'])
        self.assertEqual(x['ev'].count('/reset'), 2, 'one SBR per card')
        self.assertIn('misc1_write 0000:01:00.0 0x00340500', x['ev'])
        self.assertNotIn('xp_write', x['ev'], 'no Gen2 fallback when Gen3 trained')
        self.assertIn('PASS; log', x['out'])
        # ordering: SBR + clamp clear before any nouveau bind on the same card
        ev = x['ev']
        self.assertLess(ev.index('misc1_write 0000:01:00.0'), ev.index('write 0000:01:00.0 /sys/bus/pci/drivers/nouveau/bind'))
        self.assertLess(ev.index('write 0000:01:00.0 /sys/bus/pci/drivers/nvidia/bind'),
                        ev.index('write 0000:05:00.0 /sys/bus/pci/drivers/nvidia/unbind'),
                        'card 2 must not start before card 1 is back on nvidia')

    def test_gen2_path_explicit(self):
        x = self.run_script(['--gen2'])
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertEqual(x['ev'].count('insmod '), 6, 'tensor+policy+vector per card')
        self.assertIn('Gen2 stage PASS', x['out'])
        self.assertNotIn('/reset', x['ev'])

    def test_gen3_fused_card_refused(self):
        x = self.run_script(env_extra={'MOCK_FUSED': '0x00000001'})
        self.assertNotEqual(x['rc'], 0)
        self.assertIn('fused', x['out'])
        self.assertNotIn('/reset', x['ev'], 'no SBR on a card the clamp clear cannot help')

    def test_gen3_train_failure_falls_to_error_and_releases_override(self):
        x = self.run_script(env_extra={'MOCK_NO_GEN3': '1', 'CMP100_RETRAIN_ATTEMPTS': '2'})
        self.assertNotEqual(x['rc'], 0)
        self.assertIn('did not train to Gen3', x['out'])
        self.assertIn('write  /sys/bus/pci/devices/0000:01:00.0/driver_override', x['ev'],
                      'failure path must drop the test-hold override')

    def test_gen3_already_trained_falls_back_to_gen2_if_lost(self):
        # card 1 at Gen3 already, card 2 loses Gen3 during Tensor (simulate: never trains)
        def pre(p, put):
            put('regs/0000:01:00.0/lnksta', '3')
            put('regs/0000:01:00.0/status', '0x10130143')
        x = self.run_script(pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertIn('0000:01:00.0: already Gen3', x['out'])
        self.assertEqual(x['ev'].count('/reset'), 1)

    def test_already_unlocked_is_noop(self):
        def pre(p, put):
            for b in ['0000:01:00.0', '0000:05:00.0']:
                put(f'regs/{b}/tensor', '0x00000888')
                put(f'regs/{b}/lnksta', '3')
                put(f'regs/{b}/status', '0x10130143')
        x = self.run_script(pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertIn('already unlocked; nothing to do', x['out'])
        # a Gen2-unlocked box is done when the user only asked for Gen2
        def pre2(p, put):
            for b in ['0000:01:00.0', '0000:05:00.0']:
                put(f'regs/{b}/tensor', '0x00000888')
                put(f'regs/{b}/lnksta', '2')
        x = self.run_script(['--gen2'], pre=pre2)
        self.assertIn('already unlocked; nothing to do', x['out'])
        for forbidden in ['unbind', 'insmod', 'modprobe', 'rmmod']:
            self.assertNotIn(forbidden, x['ev'])

    def test_mixed_state_touches_only_locked_card(self):
        def pre(p, put):
            put('regs/0000:01:00.0/tensor', '0x00000888')
            put('regs/0000:01:00.0/lnksta', '2')
            put('regs/0000:01:00.0/status', '0x10120142')
        x = self.run_script(['--gen2'], pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertIn('0000:01:00.0: Tensor already unlocked', x['out'])
        self.assertIn('0000:01:00.0: already Gen2', x['out'])
        self.assertEqual(x['ev'].count('insmod '), 3)

    def test_tensor_done_gen2_pending(self):
        def pre(p, put):
            for b in ['0000:01:00.0', '0000:05:00.0']:
                put(f'regs/{b}/tensor', '0x00000888')
        x = self.run_script(['--gen2'], pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertEqual(x['ev'].count('insmod '), 4, 'only policy+vector per card')

    def test_status_is_readonly(self):
        x = self.run_script(['status'])
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertIn('[locked]', x['out'])
        self.assertNotIn('write', x['ev'])

    def test_tensor_only(self):
        x = self.run_script(['--no-gen2'])
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertEqual(x['ev'].count('insmod '), 2)
        self.assertNotIn('retrain', x['out'])
        self.assertNotIn('/reset', x['ev'])

    def test_marker_from_other_boot_blocks_until_force(self):
        def pre(p, put):
            put('var/lib/cmp100-unlock/in-progress', 'boot-0')
        x = self.run_script(pre=pre)
        self.assertNotEqual(x['rc'], 0)
        self.assertIn('previous run did not finish', x['out'])
        self.assertNotIn('unbind', x['ev'])
        x = self.run_script(['--force'], pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])

    def test_interrupted_run_firmware_restored_first(self):
        def pre(p, put):
            put('lib/firmware/nvidia/gv100/acr/ucode_load.bin', 'POLICYUCODE')
        x = self.run_script(pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertIn('interrupted run', x['out'])
        self.assertEqual(x['fw'], 'STOCKUCODE')

    def test_unknown_firmware_refused(self):
        def pre(p, put):
            put('lib/firmware/nvidia/gv100/acr/ucode_load.bin', 'DISTRO-UPDATE')
        x = self.run_script(pre=pre)
        self.assertNotEqual(x['rc'], 0)
        self.assertIn('neither stock nor a known payload', x['out'])
        self.assertNotIn('unbind', x['ev'])

    def test_failed_unbind_stops_without_recovery(self):
        x = self.run_script(env_extra={'MOCK_STICKY_UNBIND': '0000:05:00.0'})
        self.assertNotEqual(x['rc'], 0)
        self.assertIn('remains bound', x['out'])
        self.assertEqual(x['fw'], 'STOCKUCODE')
        self.assertTrue(x['marker'], 'marker must survive a failure')
        tail = x['ev'][x['ev'].rfind('/unbind'):]
        self.assertNotIn('/bind', tail, 'no rebind attempt after a failed unbind')
        self.assertIn('Gen3 stage PASS', x['out'], 'card 1 Gen3 finished before card 2 failed')
        # with --gen2 the Tensor stage runs first, so card 1's unlock must survive card 2's failure
        x = self.run_script(['--gen2'], env_extra={'MOCK_STICKY_UNBIND': '0000:05:00.0'})
        self.assertNotEqual(x['rc'], 0)
        self.assertEqual(x['regs']['0000:01:00.0'], '0x00000888', 'card 1 unlock stays')

    def test_gen2_retry_then_fail_keeps_tensor(self):
        x = self.run_script(['--gen2'], env_extra={'MOCK_NO_GEN2': '1', 'CMP100_RETRAIN_ATTEMPTS': '2'})
        self.assertNotEqual(x['rc'], 0)
        self.assertIn('did not reach Gen2 after 2 attempts', x['out'])
        self.assertEqual(x['out'].count('retrain attempt'), 2)
        self.assertEqual(x['regs']['0000:01:00.0'], '0x00000888')
        self.assertEqual(x['fw'], 'STOCKUCODE')

    def test_bad_bdf_list_rejected(self):
        for bad in ['01:00.0', '0000:01:00.0 0000:01:00.0', '0000:01:00.1']:
            x = self.run_script(env_extra={'CMP100_BDFS': bad})
            self.assertNotEqual(x['rc'], 0, bad)
            self.assertNotIn('write', x['ev'])

    def test_waits_for_late_nvidia_bind(self):
        def pre(p, put):
            (p / 'sys/bus/pci/devices/0000:05:00.0/driver').unlink()
            (p / 'sys/bus/pci/drivers/nvidia').mkdir(parents=True, exist_ok=True)
        x = self.run_script(pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertIn('0000:05:00.0: binding nvidia', x['out'])
        self.assertEqual(x['regs']['0000:05:00.0'], '0x00000888')

    def test_kernel_cmdline_skip(self):
        def pre(p, put):
            put('proc/cmdline', 'quiet cmp100.skip\n')
        x = self.run_script(pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertNotIn('unbind', x['ev'])

    def test_hbm_off_by_default(self):
        # The HBM stage is opt-in: a plain run never touches the mem-clock tool.
        x = self.run_script()
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertNotIn('cmp100-memclk', x['ev'])
        self.assertNotIn('HBM', x['out'])

    def test_hbm_enabled_applies_offset(self):
        # CMP100_HBM=877 runs the stage last, on each card now back on nvidia.
        x = self.run_script(env_extra={'CMP100_HBM': '877'})
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertEqual(x['regs']['0000:01:00.0'], '0x00000888')
        self.assertIn('cmp100-memclk apply 0000:01:00.0', x['ev'])
        self.assertIn('cmp100-memclk apply 0000:05:00.0', x['ev'])
        self.assertEqual(x['out'].count('HBM 877 MHz PASS'), 2)
        # HBM runs only after both cards are back on nvidia (end of the flow).
        self.assertLess(x['ev'].index('write 0000:05:00.0 /sys/bus/pci/drivers/nvidia/bind'),
                        x['ev'].index('cmp100-memclk apply 0000:01:00.0'))

    def test_hbm_failure_is_nonfatal(self):
        # A failed offset resets and warns, but the Tensor/PCIe unlock stands.
        x = self.run_script(env_extra={'CMP100_HBM': '877', 'MOCK_HBM_FAIL': '1'})
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertEqual(x['regs']['0000:01:00.0'], '0x00000888')
        self.assertEqual(x['regs']['0000:05:00.0'], '0x00000888')
        self.assertIn('cmp100-memclk reset 0000:01:00.0', x['ev'])
        self.assertIn('HBM stage failed', x['out'])
        self.assertNotIn('HBM 877 MHz PASS', x['out'])

    def test_hbm_bad_value_warns_and_skips(self):
        x = self.run_script(env_extra={'CMP100_HBM': '999'})
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertNotIn('cmp100-memclk', x['ev'])
        self.assertIn('unsupported', x['out'])

    def _held_drm_node(self, p, node_bdf, node='card1'):
        """Create a DRM node in the sandbox owned by `node_bdf`, plus its globe."""
        (p / 'dev/dri').mkdir(parents=True, exist_ok=True)
        (p / 'dev/dri' / node).touch()
        dev = p / 'sys/bus/pci/devices' / node_bdf
        dev.mkdir(parents=True, exist_ok=True)
        (dev / 'vendor').write_text('0x1002' if node_bdf.endswith('0c:00.0') else '0x10de')
        cls = p / 'sys/class/drm' / node
        cls.mkdir(parents=True, exist_ok=True)
        (cls / 'device').symlink_to(p / 'sys/bus/pci/devices' / node_bdf)
        return cls

    def test_foreign_drm_holder_does_not_block_the_run(self):
        """A DRM client on a NON-target GPU (boot splash, desktop) must not stop us.

        Measured on zues: plymouthd holds /dev/dri/card1, which maps to the AMD GPU
        at 0c:00.0, so the boot unit failed every reboot and the cards stayed Gen1.
        """
        def pre(p, put):
            self._held_drm_node(p, '0000:0c:00.0')
        x = self.run_script(pre=pre, env_extra={'MOCK_HELD_NODES': 'card1'})
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertIn('ignoring DRM holders on non-target devices', x['out'])
        self.assertEqual(x['regs']['0000:01:00.0'], '0x00000888')

    def test_target_drm_holder_still_blocks(self):
        """A DRM client on the target card is fatal and must still stop the run."""
        def pre(p, put):
            self._held_drm_node(p, '0000:01:00.0')
        x = self.run_script(pre=pre, env_extra={'MOCK_HELD_NODES': 'card1'})
        self.assertNotEqual(x['rc'], 0)
        self.assertIn('on a target card is open', x['out'])
        self.assertNotIn('unbind', x['ev'])

    def test_unresolvable_drm_holder_blocks(self):
        """If the node cannot be mapped to a card, stay conservative and refuse."""
        def pre(p, put):
            (p / 'dev/dri').mkdir(parents=True, exist_ok=True)
            (p / 'dev/dri/card7').touch()
        x = self.run_script(pre=pre, env_extra={'MOCK_HELD_NODES': 'card7'})
        self.assertNotEqual(x['rc'], 0)
        self.assertIn('on a target card is open', x['out'])

    def test_nvidia_node_holder_blocks_even_when_targets_are_scoped(self):
        """A CUDA client is always our client, regardless of CMP100_BDFS scoping."""
        def pre(p, put):
            (p / 'dev').mkdir(parents=True, exist_ok=True)
            (p / 'dev/nvidia0').touch()
        x = self.run_script(pre=pre, env_extra={'MOCK_HELD_NODES': 'nvidia0'})
        self.assertNotEqual(x['rc'], 0)
        self.assertIn('on a target card is open', x['out'])

    # ---- dry run ----
    # Mocked commands that change hardware or the system. A dry run may read
    # registers and config space (busybox devmem/setpci without a value, nvidia-smi),
    # but none of these may appear in the event log.
    DRY_FORBIDDEN = ['write ', 'insmod', 'rmmod', 'modprobe', 'misc1_write', 'xp_write',
                     'systemctl stop', 'systemctl start', 'cmp100-memclk']

    def assert_no_writes(self, x):
        self.assertEqual(x['changed'], [], 'dry run changed files in the sandbox')
        for forbidden in self.DRY_FORBIDDEN:
            self.assertNotIn(forbidden, x['ev'], f'dry run ran a mutating command: {forbidden}')
        setpci_writes = [line for line in x['ev'].splitlines()
                         if line.startswith('setpci') and '=' in line]
        self.assertEqual(setpci_writes, [], 'dry run wrote PCI config space')
        self.assertEqual(x['regs'], {'0000:01:00.0': '0x00000999', '0000:05:00.0': '0x00000999'})
        self.assertEqual(x['fw'], 'STOCKUCODE')
        self.assertEqual(x['autoprobe'], '1')
        self.assertFalse(x['marker'])

    def test_dry_run_writes_nothing_and_prints_plan(self):
        x = self.run_script(['--dry-run'])
        self.assertEqual(x['rc'], 0, x['out'])
        self.assert_no_writes(x)
        out = x['out']
        self.assertIn('DRY RUN, nothing will be changed', out)
        self.assertIn('DRY-RUN complete: nothing was changed', out)
        for bdf in ['0000:01:00.0', '0000:05:00.0']:
            self.assertIn(f'would: {bdf}: unbind nvidia (driver_override=test-hold), secondary bus reset', out)
            self.assertIn(f'would: {bdf}: Tensor unlock: insmod', out)
        self.assertIn('would: rmmod nvidia_uvm (reloaded afterwards)', out)
        self.assertIn('would: modprobe --config /dev/null nouveau modeset=2 noaccel=1 runpm=0', out)
        self.assertIn('CAP_EXP+30.w=0003:000f', out)
        self.assertIn('nvidia-smi', x['ev'], 'the read-only nvidia-smi check still runs')
        # Control: the same sandbox without --dry-run does change things, so an
        # empty change list above is a real result, not a blind snapshot.
        real = self.run_script()
        self.assertEqual(real['rc'], 0, real['out'])
        self.assertNotEqual(real['changed'], [])

    def test_dry_run_env_var_and_hbm_plan(self):
        x = self.run_script(env_extra={'CMP100_DRY_RUN': '1', 'CMP100_HBM': '877'})
        self.assertEqual(x['rc'], 0, x['out'])
        self.assert_no_writes(x)
        self.assertIn('would: 0000:01:00.0: cmp100-memclk apply 0000:01:00.0', x['out'])
        self.assertIn('would: 0000:05:00.0: cmp100-memclk apply 0000:05:00.0', x['out'])
        # CMP100_DRY_RUN=0 is a normal run
        x = self.run_script(env_extra={'CMP100_DRY_RUN': '0'})
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertEqual(x['regs']['0000:01:00.0'], '0x00000888')

    def test_dry_run_gen2_plans_signed_writes(self):
        x = self.run_script(['--dry-run', '--gen2'])
        self.assertEqual(x['rc'], 0, x['out'])
        self.assert_no_writes(x)
        self.assertNotIn('secondary bus reset', x['out'])
        self.assertEqual(x['out'].count("PCIe policy 0x88610=1: insmod"), 2)
        self.assertEqual(x['out'].count("PCIe vector 0x8872c=6: insmod"), 2)

    def test_dry_run_reports_firmware_restore_without_doing_it(self):
        def pre(p, put):
            put('lib/firmware/nvidia/gv100/acr/ucode_load.bin', 'POLICYUCODE')
        x = self.run_script(['--dry-run'], pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertIn('interrupted run', x['out'])
        self.assertIn('would: restore stock firmware', x['out'])
        self.assertEqual(x['fw'], 'POLICYUCODE', 'dry run must leave the firmware alone')
        self.assertEqual(x['changed'], [])

    def test_dry_run_keeps_every_refusal(self):
        """Safety checks still stop a dry run, exactly where a real run would stop."""
        def unknown_fw(p, put):
            put('lib/firmware/nvidia/gv100/acr/ucode_load.bin', 'DISTRO-UPDATE')

        def stale_marker(p, put):
            put('var/lib/cmp100-unlock/in-progress', 'boot-0')

        def nvidia_node(p, put):
            (p / 'dev').mkdir(parents=True, exist_ok=True)
            (p / 'dev/nvidia0').touch()

        def nouveau_loaded(p, put):
            (p / 'sys/module/nouveau').mkdir(parents=True)

        cases = [
            ('fused', None, {'MOCK_FUSED': '0x00000001'}),
            ('neither stock nor a known payload', unknown_fw, {}),
            ('previous run did not finish', stale_marker, {}),
            ('on a target card is open', nvidia_node, {'MOCK_HELD_NODES': 'nvidia0'}),
            ('nouveau already loaded', nouveau_loaded, {}),
            ('unsupported BDF', None, {'CMP100_BDFS': '0000:01:00.1'}),
        ]
        for msg, pre, env in cases:
            with self.subTest(msg):
                x = self.run_script(['--dry-run'], pre=pre, env_extra=env)
                self.assertNotEqual(x['rc'], 0, x['out'])
                self.assertIn(msg, x['out'])
                self.assertEqual(x['changed'], [])
                self.assertNotIn('write ', x['ev'])
                self.assertNotIn('DRY-RUN complete', x['out'])

    def test_dry_run_tensor_plan_follows_card_state(self):
        # Card 1: Tensor unlocked and Gen3 -> no reset, no signed write planned.
        # Card 2: Tensor unlocked but Gen1 -> the planned bus reset returns Tensor to
        # stock, so the plan must include the signed write again.
        def pre(p, put):
            put('regs/0000:01:00.0/tensor', '0x00000888')
            put('regs/0000:01:00.0/lnksta', '3')
            put('regs/0000:01:00.0/status', '0x10130143')
            put('regs/0000:05:00.0/tensor', '0x00000888')
        x = self.run_script(['--dry-run'], pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertEqual(x['changed'], [])
        self.assertIn('0000:01:00.0: Tensor already unlocked; no signed write', x['out'])
        self.assertNotIn('0000:01:00.0: Tensor unlock: insmod', x['out'])
        self.assertIn('would: 0000:05:00.0: Tensor unlock: insmod', x['out'])

    def test_dry_run_already_unlocked(self):
        def pre(p, put):
            for b in ['0000:01:00.0', '0000:05:00.0']:
                put(f'regs/{b}/tensor', '0x00000888')
                put(f'regs/{b}/lnksta', '3')
                put(f'regs/{b}/status', '0x10130143')
        x = self.run_script(['--dry-run'], pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertIn('already unlocked; nothing to do', x['out'])
        self.assertEqual(x['changed'], [])

    def test_dry_run_config_cannot_toggle_it(self):
        # /etc/cmp100-unlock.conf is sourced after the flag is fixed; a config
        # that sets CMP100_DRY_RUN=0 does not turn a requested dry run into a real one.
        def pre(p, put):
            put('etc/cmp100-unlock.conf', 'CMP100_DRY_RUN=0\n')
        x = self.run_script(['--dry-run'], pre=pre)
        self.assertEqual(x['rc'], 0, x['out'])
        self.assertEqual(x['changed'], [])
        self.assertIn('DRY-RUN complete', x['out'])


# ---------------------------------------------------------------------------
# install.sh / uninstall.sh dry run.
#
# The scripts run against a fake root: every absolute system path in them
# (/sys, /proc, /etc, /lib, /usr, /var, /run) is rewritten into a temp tree, and
# every command that changes the system (install, systemctl, apt-get, make, ...)
# is a logging stub first on PATH. The fake root is snapshotted before and after.
# ---------------------------------------------------------------------------
SYS_PATH = re.compile(r'(?<![\w.$/}-])(?=/(?:sys|proc|etc|lib|lib64|usr|var|run)(?:/|\b))')

STUB = """#!/usr/bin/env bash
printf '%s\\n' "${0##*/} $*" >> "$EVENTS"
"""
STUBS = {
    # mutating commands: log only. If a dry run calls one, the event shows it.
    'install': '', 'apt-get': '', 'insmod': '', 'rmmod': '', 'modprobe': '',
    'setpci': '', 'busybox': '', 'zstd': '', 'gcc': 'exit 1\n',
    'systemctl': 'case $1 in is-enabled|is-active) exit 1;; get-default) echo multi-user.target;; esac\n',
    'mokutil': 'echo "SecureBoot disabled"\n',
    'fuser': 'exit 1\n',
    'nvidia-smi': 'echo ok\n',
    'modinfo': 'echo "$(uname -r) SMP mod_unload"\n',
    'make': ('dir=; while (( $# )); do [[ $1 == -C ]] && { dir=$2; shift; }; shift; done\n'
             '[[ " ${*:-} " == *clean* || -z $dir ]] || : > "$dir/gv100_nouveau_acr_hook.ko"\n'),
    # stands in for tools/build_payloads.py (the real one needs the real firmware hashes)
    'python3': ('[[ -n ${MOCK_PAYLOAD_FAIL:-} ]] && exit 1\n'
                'out=; while (( $# )); do [[ $1 == --output ]] && out=$2; shift; done\n'
                'mkdir -p "$out"\n'
                'for n in fecs_sig.candidate-c-504 bl.load-candidate-c ucode_load.tensor-success-lsb-restore '
                'ucode_load.pcie-policy-88610-1 ucode_load.pcie-vector-8872c-6; do echo "$n" > "$out/$n.bin"; done\n'),
}


class InstallScripts(unittest.TestCase):
    def sandbox(self, td, script):
        """Fake root + stubs + rewritten copy of `script`. Returns (root, script path, env)."""
        td = Path(td)
        root, bindir, scratch = td / 'root', td / 'bin', td / 'scratch'
        for d in (root, bindir, scratch):
            d.mkdir()
        for name, body in STUBS.items():
            f = bindir / name
            f.write_text(STUB + body)
            f.chmod(0o755)
        text = SYS_PATH.sub(str(root), (ROOT / script).read_text())
        text = text.replace('ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)', f'ROOT={ROOT}')
        out = td / script
        out.write_text(text)
        env = {k: v for k, v in os.environ.items() if not k.startswith('CMP100_')}
        env.update(PATH=f'{bindir}:{os.environ["PATH"]}', EVENTS=str(td / 'events'), TMPDIR=str(scratch))
        return root, out, env

    def run_in(self, td, script, args, env, extra=None):
        e = dict(env, **(extra or {}))
        r = subprocess.run(['bash', str(script), *args], env=e, capture_output=True, text=True, timeout=60)
        ev = Path(td, 'events').read_text() if Path(td, 'events').exists() else ''
        return r.returncode, r.stdout + r.stderr, ev

    def install_root(self, root, device='0x1df4'):
        def put(rel, txt):
            f = root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(txt)
        put('sys/bus/pci/devices/0000:01:00.0/vendor', '0x10de')
        put('sys/bus/pci/devices/0000:01:00.0/device', device)
        put('lib/firmware/nvidia/gv100/gr/fecs_sig.bin', 'STOCKFECS')
        put('lib/firmware/nvidia/gv100/acr/bl.bin', 'STOCKBL')
        put('lib/firmware/nvidia/gv100/acr/ucode_load.bin', 'STOCKUCODE')
        put('proc/version', 'Linux version test (builder) #1 SMP\n')
        (root / 'lib/modules' / os.uname().release / 'build').mkdir(parents=True)
        (root / 'etc').mkdir(exist_ok=True)
        return put

    def test_install_dry_run_writes_nothing(self):
        for args, extra in [(['--dry-run'], {}), (['--run'], {'CMP100_DRY_RUN': '1'})]:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as td:
                root, script, env = self.sandbox(td, 'install.sh')
                self.install_root(root)
                before = snapshot(root)
                rc, out, ev = self.run_in(td, script, args, env, extra)
                self.assertEqual(rc, 0, out)
                self.assertEqual(changed_paths(before, snapshot(root)), [], out)
                self.assertEqual(list(Path(td, 'scratch').iterdir()), [], 'scratch dir left behind')
                calls = ev.splitlines()
                for forbidden in ('install', 'apt-get', 'systemctl enable', 'systemctl disable',
                                  'systemctl daemon-reload', 'systemctl start', 'insmod', 'modprobe'):
                    self.assertFalse([c for c in calls if c.startswith(forbidden)], f'{forbidden} ran: {ev}')
                # the checks that need scratch space ran there, not in the system tree
                py = [c for c in calls if c.startswith('python3 ')]
                self.assertEqual(len(py), 1, ev)
                self.assertIn(f'--output {td}/scratch/', py[0])
                self.assertIn(f'--ucode {td}/scratch/', py[0])
                mk = [c for c in calls if c.startswith('make -C ')]
                self.assertTrue(mk and all(f'-C {td}/scratch/' in c for c in mk), ev)
                # and the plan names every change a real install makes
                for want in (f'would run: install -m 0755 {ROOT}/sbin/cmp100-unlock {root}/usr/local/sbin/cmp100-unlock',
                             f'would run: install -m 0644 {ROOT}/systemd/cmp100-unlock.service {root}/etc/systemd/system/',
                             f'would run: install -m 0644 {ROOT}/cmp100-unlock.conf {root}/etc/cmp100-unlock.conf',
                             f'would write {root}/var/lib/cmp100-unlock/manifest.env',
                             'would run: systemctl enable cmp100-unlock.service',
                             'dry run complete: nothing was changed'):
                    self.assertIn(want, out)
                if '--run' in args:
                    self.assertIn('would run: systemctl start cmp100-unlock.service', out)

    def test_install_dry_run_keeps_refusals(self):
        def open_module(root, put):
            put('proc/driver/nvidia/version', 'NVRM version: NVIDIA UNIX Open Kernel Module for x86_64  550.1\n')

        cases = [
            ('no CMP 100-210', {'device': '0x1db4'}, None, {}),
            ('open kernel module detected', {}, open_module, {}),
            ('payload build failed', {}, None, {'MOCK_PAYLOAD_FAIL': '1'}),
        ]
        for msg, kw, pre, extra in cases:
            with self.subTest(msg), tempfile.TemporaryDirectory() as td:
                root, script, env = self.sandbox(td, 'install.sh')
                put = self.install_root(root, **kw)
                if pre:
                    pre(root, put)
                before = snapshot(root)
                rc, out, ev = self.run_in(td, script, ['--dry-run'], env, extra)
                self.assertNotEqual(rc, 0, out)
                self.assertIn(msg, out)
                self.assertEqual(changed_paths(before, snapshot(root)), [])

    def uninstall_root(self, root):
        files = ['etc/systemd/system/cmp100-unlock.service', 'usr/local/sbin/cmp100-unlock',
                 'usr/local/bin/cmp100-bench', 'etc/modprobe.d/cmp100-unlock.conf',
                 'usr/lib/cmp100-unlock/gv100_nouveau_acr_hook.ko', 'etc/cmp100-unlock.conf',
                 'var/log/cmp100-unlock/run-1.log', 'var/lib/cmp100-unlock/manifest.env']
        for rel in files:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text('x')
        for name, sub in [('fecs_sig.bin', 'gr'), ('bl.bin', 'acr'), ('ucode_load.bin', 'acr')]:
            (root / 'var/lib/cmp100-unlock/stock').mkdir(parents=True, exist_ok=True)
            (root / 'var/lib/cmp100-unlock/stock' / name).write_text('STOCK')
            (root / 'lib/firmware/nvidia/gv100' / sub).mkdir(parents=True, exist_ok=True)
            (root / 'lib/firmware/nvidia/gv100' / sub / name).write_text('PAYLOAD')

    def test_uninstall_dry_run_writes_nothing(self):
        for args, extra in [(['--dry-run', '--purge'], {}), (['--purge'], {'CMP100_DRY_RUN': '1'})]:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as td:
                root, script, env = self.sandbox(td, 'uninstall.sh')
                self.uninstall_root(root)
                before = snapshot(root)
                rc, out, ev = self.run_in(td, script, args, env, extra)
                self.assertEqual(rc, 0, out)
                self.assertEqual(changed_paths(before, snapshot(root)), [])
                self.assertEqual(ev, '', 'no stubbed command may run')
                self.assertIn(f'would run: rm -rf {root}/usr/lib/cmp100-unlock', out)
                self.assertIn(f'would run: rm -rf {root}/var/lib/cmp100-unlock {root}/etc/cmp100-unlock.conf', out)
                self.assertIn(f'would run: cp -f {root}/var/lib/cmp100-unlock/stock/ucode_load.bin', out)
                self.assertIn('would run: systemctl disable --now cmp100-unlock.service', out)
                self.assertIn('dry run complete: nothing was changed', out)

    def test_uninstall_without_flag_is_unchanged(self):
        """Control: the same sandbox without --dry-run removes everything as before."""
        with tempfile.TemporaryDirectory() as td:
            root, script, env = self.sandbox(td, 'uninstall.sh')
            self.uninstall_root(root)
            # the runner may not be root; take the root check out of this copy only
            text = script.read_text()
            check = '[[ $EUID -eq 0 ]]'
            self.assertIn(check, text)
            script.write_text(text.replace(check, 'true'))
            rc, out, ev = self.run_in(td, script, ['--purge'], env)
            self.assertEqual(rc, 0, out)
            self.assertIn('cmp100-unlock removed', out)
            self.assertIn('systemctl disable --now cmp100-unlock.service', ev)
            self.assertFalse((root / 'usr/lib/cmp100-unlock').exists())
            self.assertFalse((root / 'var/lib/cmp100-unlock').exists())
            self.assertFalse((root / 'usr/local/sbin/cmp100-unlock').exists())
            self.assertEqual((root / 'lib/firmware/nvidia/gv100/acr/ucode_load.bin').read_text(), 'STOCK')

    def test_rewrite_covers_every_system_path(self):
        """Guard for the harness itself: no absolute system path survives the rewrite."""
        leftover = re.compile(r'(?<![\w.$/}-])/(?:sys|proc|etc|lib|lib64|usr|var|run)(?:/|\b)')
        for script in ('install.sh', 'uninstall.sh'):
            with tempfile.TemporaryDirectory() as td:
                root, out, env = self.sandbox(td, script)
                body = out.read_text().split('\n', 1)[1]   # skip the shebang
                self.assertEqual(leftover.findall(body), [], script)


if __name__ == '__main__':
    unittest.main(verbosity=2)
