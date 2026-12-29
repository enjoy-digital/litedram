#
# This file is part of LiteDRAM.
#
# Copyright (c) 2018-2019 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import unittest
import random

from migen import *

from litedram.common import *
from litedram.core.controller import LiteDRAMController
from litedram.core.crossbar import LiteDRAMCrossbar
from litedram.frontend.adapter import LiteDRAMNativePortConverter
from litedram.frontend.axi import *
from litedram.modules import MT41K128M16
from litedram.phy.model import SDRAMPHYModel

from test.common import *

from litex.gen.sim import *


# Burst/Beat Helpers -------------------------------------------------------------------------------

class Burst:
    def __init__(self, addr, type=BURST_FIXED, len=0, size=0):
        self.addr = addr
        self.type = type
        self.len  = len
        self.size = size

    def to_beats(self):
        r = []
        for i in range(self.len + 1):
            if self.type == BURST_INCR:
                offset = i*2**(self.size)
                r += [Beat(self.addr + offset)]
            elif self.type == BURST_WRAP:
                offset = (i*2**(self.size))%((2**self.size)*(self.len))
                r += [Beat(self.addr + offset)]
            else:
                r += [Beat(self.addr)]
        return r


class Beat:
    def __init__(self, addr):
        self.addr = addr

# Access Helpers -----------------------------------------------------------------------------------

class Access(Burst):
    def __init__(self, addr, data, strb, id, **kwargs):
        Burst.__init__(self, addr, **kwargs)
        self.data = data
        self.strb = strb
        self.id   = id


class Write(Access): pass

class Read(Access): pass

def strb_to_mask(strb, data_width):
    mask = 0
    for i in reversed(range(data_width//8)):
        mask <<= 8
        if (strb >> i) & 0x1:
            mask |= 0xff
    return mask

# Test AXI -----------------------------------------------------------------------------------------

class TestAXI(unittest.TestCase):
    def _test_axi2native(self,
        naccesses=16, simultaneous_writes_reads=False,
        # AXI WRAP burst support of the DUT (the harness only issues INCR/FIXED bursts).
        with_wrap = True,
        # Random: 0: min (no random), 100: max.
        # Burst randomness
        id_rand_enable   = False,
        len_rand_enable  = False,
        data_rand_enable = False,
        # Flow valid randomness
        aw_valid_random = 0,
        w_valid_random  = 0,
        ar_valid_random = 0,
        r_valid_random  = 0,
        # Flow ready randomness
        w_ready_random  = 0,
        b_ready_random  = 0,
        r_ready_random  = 0,
        # AXI base address of the DRAM
        base_address    = 0
        ):

        def writes_cmd_generator(axi_port, writes):
            prng = random.Random(42)
            for write in writes:
                while prng.randrange(100) < aw_valid_random:
                    yield
                # Send command
                yield axi_port.aw.valid.eq(1)
                yield axi_port.aw.addr.eq(base_address + (write.addr<<2))
                yield axi_port.aw.burst.eq(write.type)
                yield axi_port.aw.len.eq(write.len)
                yield axi_port.aw.size.eq(write.size)
                yield axi_port.aw.id.eq(write.id)
                yield
                while (yield axi_port.aw.ready) == 0:
                    yield
                yield axi_port.aw.valid.eq(0)

        def writes_data_generator(axi_port, writes):
            prng = random.Random(42)
            for write in writes:
                for i, (data, strb) in enumerate(zip(write.data, write.strb)):
                    while prng.randrange(100) < w_valid_random:
                        yield
                    # Send data
                    yield axi_port.w.valid.eq(1)
                    if (i == (len(write.data) - 1)):
                        yield axi_port.w.last.eq(1)
                    else:
                        yield axi_port.w.last.eq(0)
                    yield axi_port.w.data.eq(data)
                    yield axi_port.w.strb.eq(strb)
                    yield
                    while (yield axi_port.w.ready) == 0:
                        yield
                    yield axi_port.w.valid.eq(0)
            axi_port.reads_enable = True

        def writes_response_generator(axi_port, writes):
            prng = random.Random(42)
            self.writes_id_errors = 0
            for write in writes:
                # Wait response
                yield axi_port.b.ready.eq(0)
                yield
                while (yield axi_port.b.valid) == 0:
                    yield
                while prng.randrange(100) < b_ready_random:
                    yield
                yield axi_port.b.ready.eq(1)
                yield
                if (yield axi_port.b.id) != write.id:
                    self.writes_id_errors += 1
            axi_port.writes_done = True

        def reads_cmd_generator(axi_port, reads):
            prng = random.Random(42)
            while not axi_port.reads_enable:
                yield
            for read in reads:
                # AXI does not order reads with writes: wait for write responses before checked reads.
                while (not read.dummy) and (not axi_port.writes_done):
                    yield
                while prng.randrange(100) < ar_valid_random:
                    yield
                # Send command
                yield axi_port.ar.valid.eq(1)
                yield axi_port.ar.addr.eq(base_address + (read.addr<<2))
                yield axi_port.ar.burst.eq(read.type)
                yield axi_port.ar.len.eq(read.len)
                yield axi_port.ar.size.eq(read.size)
                yield axi_port.ar.id.eq(read.id)
                yield
                while (yield axi_port.ar.ready) == 0:
                    yield
                yield axi_port.ar.valid.eq(0)

        def reads_response_data_generator(axi_port, reads):
            prng = random.Random(42)
            self.reads_data_errors = 0
            self.reads_id_errors   = 0
            self.reads_last_errors = 0
            while not axi_port.reads_enable:
                yield
            for read in reads:
                for i, (data, strb) in enumerate(zip(read.data, read.strb)):
                    # Wait data / response
                    yield axi_port.r.ready.eq(0)
                    yield
                    while (yield axi_port.r.valid) == 0:
                        yield
                    while prng.randrange(100) < r_ready_random:
                        yield
                    yield axi_port.r.ready.eq(1)
                    yield
                    data_ref = data                    & strb_to_mask(strb, axi_port.data_width)
                    data_cur = (yield axi_port.r.data) & strb_to_mask(strb, axi_port.data_width)
                    if data_ref != data_cur:
                        print(f"ref: {data_ref:08x} vs cur: {data_cur:08x}")
                        self.reads_data_errors += 1
                    if (yield axi_port.r.id) != read.id:
                        self.reads_id_errors += 1
                    if i == (len(read.data) - 1):
                        if (yield axi_port.r.last) != 1:
                            self.reads_last_errors += 1
                    else:
                        if (yield axi_port.r.last) != 0:
                            self.reads_last_errors += 1

        # DUT
        axi_port  = LiteDRAMAXIPort(data_width=32, address_width=32, id_width=8)
        dram_port = LiteDRAMNativePort("both", 32, 32)
        dut       = LiteDRAMAXI2Native(axi_port, dram_port, with_read_modify_write=True,
            base_address=base_address, with_wrap=with_wrap)
        mem       = DRAMMemory(32, 1024)

        # Generate writes/reads
        prng   = random.Random(42)
        writes = []
        offset = 1
        for i in range(naccesses):
            _id   = prng.randrange(2**8)        if   id_rand_enable else i
            _len  = prng.randrange(32)          if  len_rand_enable else i
            _data = [prng.randrange(2**32)      if data_rand_enable else    j for j in range(_len + 1)]
            _strb = [prng.randrange(2**(32//8)) if data_rand_enable else 0xff for j in range(_len + 1)]
            writes.append(Write(offset, _data, _strb, _id, type=BURST_INCR, len=_len, size=log2_int(32//8)))
            offset += _len + 1
        # Dummy reads (simultaneous with writes) before the effective reads.
        dummy_reads = [Read(1023, [0], [2**(32//8)-1], 0, type=BURST_FIXED, len=0, size=log2_int(32//8)) for _ in range(32)]
        for read in dummy_reads:
            read.dummy = True
        for write in writes:
            write.dummy = False
        reads = dummy_reads + writes

        # Simulation
        axi_port.writes_done = False
        if simultaneous_writes_reads:
            axi_port.reads_enable = True
        else:
            axi_port.reads_enable = False # Will be set by writes_data_generator
        generators = [
            writes_cmd_generator(axi_port, writes),
            writes_data_generator(axi_port, writes),
            writes_response_generator(axi_port, writes),
            reads_cmd_generator(axi_port, reads),
            reads_response_data_generator(axi_port, reads),
            mem.read_handler(dram_port, rdata_valid_random=r_valid_random),
            mem.write_handler(dram_port, wdata_ready_random=w_ready_random)
        ]
        run_simulation(dut, generators)
        #mem.show_content()
        self.assertEqual(self.writes_id_errors, 0)
        self.assertEqual(self.reads_data_errors, 0)
        self.assertEqual(self.reads_id_errors, 0)
        self.assertEqual(self.reads_last_errors, 0)

    # Test with no randomness
    def test_axi2native_non_pow2_base_address(self):
        # The DRAM does not have to be mapped at a power-of-two address.
        self._test_axi2native(base_address=0x40010000)

    def test_axi2native_writes_then_reads_no_random(self):
        self._test_axi2native(simultaneous_writes_reads=False)

    def test_axi2native_writes_and_reads_no_random(self):
        self._test_axi2native(simultaneous_writes_reads=True)

    # Test without WRAP burst support (INCR/FIXED bursts only).
    def test_axi2native_without_wrap(self):
        self._test_axi2native(simultaneous_writes_reads=False, with_wrap=False)

    # Test randomness one parameter at a time
    def test_axi2native_writes_then_reads_random_bursts(self):
        self._test_axi2native(
            simultaneous_writes_reads = False,
            id_rand_enable   = True,
            len_rand_enable  = True,
            data_rand_enable = True)

    def test_axi2native_writes_and_reads_random_bursts(self):
        self._test_axi2native(
            simultaneous_writes_reads = True,
            id_rand_enable   = True,
            len_rand_enable  = True,
            data_rand_enable = True)

    def test_axi2native_random_w_ready(self):
        self._test_axi2native(w_ready_random=90)

    def test_axi2native_random_b_ready(self):
        self._test_axi2native(b_ready_random=90)

    def test_axi2native_random_r_ready(self):
        self._test_axi2native(r_ready_random=90)

    def test_axi2native_random_aw_valid(self):
        self._test_axi2native(aw_valid_random=90)

    def test_axi2native_random_w_valid(self):
        self._test_axi2native(w_valid_random=90)

    def test_axi2native_random_ar_valid(self):
        self._test_axi2native(ar_valid_random=90)

    def test_axi2native_random_r_valid(self):
        self._test_axi2native(r_valid_random=90)

    def test_axi2native_write_data_waits_for_cmd(self):
        axi_port  = LiteDRAMAXIPort(data_width=32, address_width=32, id_width=8)
        dram_port = LiteDRAMNativePort("both", 32, 32)
        dut       = LiteDRAMAXI2Native(axi_port, dram_port)

        self.unreserved_wdata_errors = 0

        def axi_write_generator():
            yield axi_port.aw.valid.eq(1)
            yield axi_port.aw.addr.eq(0)
            yield axi_port.aw.burst.eq(BURST_INCR)
            yield axi_port.aw.len.eq(0)
            yield axi_port.aw.size.eq(log2_int(32//8))
            yield axi_port.aw.id.eq(1)

            yield axi_port.w.valid.eq(1)
            yield axi_port.w.data.eq(0x12345678)
            yield axi_port.w.strb.eq(0xf)
            yield axi_port.w.last.eq(1)
            while (yield axi_port.w.ready) == 0:
                yield
            yield axi_port.w.valid.eq(0)

            for _ in range(8):
                yield

        def native_ready_monitor():
            yield dram_port.cmd.ready.eq(0)
            yield dram_port.wdata.ready.eq(1)
            for _ in range(8):
                if (yield dram_port.wdata.valid):
                    self.unreserved_wdata_errors += 1
                yield

        run_simulation(dut, [axi_write_generator(), native_ready_monitor()])
        self.assertEqual(self.unreserved_wdata_errors, 0)

    def _axi2native_single_writes(self, writes, w_buffer_depth=16, with_read_modify_write=False,
        mem_init=[], w_delay=0, aw_delay=0, b_ready_delay=0, ncycles=1000, dram_width=32,
        first_b=None):
        # Issue single-beat writes with independent AW/W timings and return (B IDs, memory).
        axi_port  = LiteDRAMAXIPort(data_width=32, address_width=32, id_width=8)
        dram_port = LiteDRAMNativePort("both", 32, 32)
        dut       = LiteDRAMAXI2Native(axi_port, dram_port,
            w_buffer_depth         = w_buffer_depth,
            with_read_modify_write = with_read_modify_write)
        if dram_width != 32:
            # Connect the bridge before attaching the up-converter.
            narrow = LiteDRAMNativePort("both", 32, 32)
            dut.comb += dram_port.connect(narrow)
            dram_port = LiteDRAMNativePort("both", 32, dram_width)
            dut.submodules.converter = LiteDRAMNativePortConverter(narrow, dram_port)
        mem = DRAMMemory(dram_width, 1024, init=mem_init)
        b_ids     = []

        def aw_generator():
            for _ in range(aw_delay):
                yield
            for addr, data, strb, _id in writes:
                yield axi_port.aw.valid.eq(1)
                yield axi_port.aw.addr.eq(addr)
                yield axi_port.aw.burst.eq(BURST_INCR)
                yield axi_port.aw.len.eq(0)
                yield axi_port.aw.size.eq(log2_int(32//8))
                yield axi_port.aw.id.eq(_id)
                yield
                while (yield axi_port.aw.ready) == 0:
                    yield
                yield axi_port.aw.valid.eq(0)

        def w_generator():
            for _ in range(w_delay):
                yield
            for addr, data, strb, _id in writes:
                yield axi_port.w.valid.eq(1)
                yield axi_port.w.data.eq(data)
                yield axi_port.w.strb.eq(strb)
                yield axi_port.w.last.eq(1)
                yield
                while (yield axi_port.w.ready) == 0:
                    yield
                yield axi_port.w.valid.eq(0)

        def b_generator():
            yield axi_port.b.ready.eq(0)
            for _ in range(b_ready_delay):
                yield
                if first_b is not None and not first_b and (yield axi_port.b.valid):
                    first_b.append(mem.mem[writes[0][0]//(dram_width//8)])
            yield axi_port.b.ready.eq(1)
            for _ in range(ncycles):
                yield
                if (yield axi_port.b.valid) and (yield axi_port.b.ready):
                    b_ids.append((yield axi_port.b.id))

        generators = [
            aw_generator(),
            w_generator(),
            b_generator(),
            mem.read_handler(dram_port),
            mem.write_handler(dram_port),
        ]
        run_simulation(dut, generators)
        return b_ids, mem

    def test_axi2native_b_backpressure(self):
        # Holding BREADY low across more writes than the response buffer can hold must stall the
        # writes, not drop their responses.
        for depth in [2, 4]:
            for with_read_modify_write in [False, True]:
                with self.subTest(depth=depth, with_read_modify_write=with_read_modify_write):
                    writes = [(4*(16 + i), 0x100 + i, 0xf, i) for i in range(2*depth + 1)]
                    b_ids, mem = self._axi2native_single_writes(writes,
                        w_buffer_depth         = depth,
                        with_read_modify_write = with_read_modify_write,
                        b_ready_delay          = 200)
                    self.assertEqual(b_ids, [_id for _, _, _, _id in writes])
                    for addr, data, _, _ in writes:
                        self.assertEqual(mem.mem[addr//4], data)

    def test_axi2native_b_backpressure_up_converted(self):
        # More bursts than response slots, including partial read-modify-writes.
        first_b = []
        initial = (1 << 128) - 1
        writes = [(16*i, 0x100 + i, 0x3, 7 - i) for i in range(5)]
        expected = [(initial & ~0xffff) | data for _, data, _, _ in writes]
        b_ids, mem = self._axi2native_single_writes(writes, w_buffer_depth=2,
            with_read_modify_write=True, b_ready_delay=200, dram_width=128,
            mem_init=[initial]*5, first_b=first_b)
        self.assertEqual(first_b, expected[:1])
        self.assertEqual(b_ids, [7, 6, 5, 4, 3])
        self.assertEqual(mem.mem[:5], expected)

    def test_axi2native_b_backpressure_rmw_partial(self):
        # Same with partial writes going through the Read-Modify-Write path.
        writes = [(4*(16 + i), 0x100 + i, 0x1, i) for i in range(5)]
        b_ids, mem = self._axi2native_single_writes(writes,
            w_buffer_depth         = 2,
            with_read_modify_write = True,
            mem_init               = [0xaabbcc00]*32,
            b_ready_delay          = 200)
        self.assertEqual(b_ids, [_id for _, _, _, _id in writes])
        for addr, data, _, _ in writes:
            self.assertEqual(mem.mem[addr//4], 0xaabbcc00 | (data & 0xff))

    def test_axi2native_rmw_w_before_aw(self):
        # A partial W beat arriving before its AW must be merged at the AW address and answered
        # with the AW ID.
        for warmup in [False, True]:
            with self.subTest(warmup=warmup):
                mem_init = [0]*64
                mem_init[0]  = 0xaabbcc11
                mem_init[16] = 0x11223344
                writes = [(0x40, 0x000000dd, 0x1, 7)]
                if warmup:
                    writes = [(0x80, 0x55667788, 0xf, 3)] + writes
                b_ids, mem = self._axi2native_single_writes(writes,
                    with_read_modify_write = True,
                    mem_init               = mem_init,
                    aw_delay               = 40)
                self.assertEqual(b_ids, [_id for _, _, _, _id in writes])
                self.assertEqual(mem.mem[0],  0xaabbcc11)
                self.assertEqual(mem.mem[16], 0x112233dd)
                if warmup:
                    self.assertEqual(mem.mem[32], 0x55667788)

    def test_axi2native_rmw_partial_w_behind_buffered_w(self):
        # A partial W beat queued behind full W beats whose AWs have not been seen yet must not
        # be merged at the address of the first buffered write.
        mem_init = [0]*64
        mem_init[18] = 0x11223344
        writes = [
            (0x40, 0x01010101, 0xf, 1),
            (0x44, 0x02020202, 0xf, 2),
            (0x48, 0x000000dd, 0x1, 3),
        ]
        b_ids, mem = self._axi2native_single_writes(writes,
            with_read_modify_write = True,
            mem_init               = mem_init,
            aw_delay               = 40)
        self.assertEqual(b_ids, [1, 2, 3])
        self.assertEqual(mem.mem[16], 0x01010101)
        self.assertEqual(mem.mem[17], 0x02020202)
        self.assertEqual(mem.mem[18], 0x112233dd)

    def _axi2native_rmw_burst(self, data_width, beats, addr=0x40,
        with_read_modify_write=True, write_handler=DRAMMemory.write_handler):
        # Issue one INCR burst on a port converted to 128-bit and return the memory: read-modify-write
        # has to get its read data back in the middle of a burst, with the up-converter gathering.
        class DUT(Module):
            def __init__(self):
                self.axi  = LiteDRAMAXIPort(data_width=data_width, address_width=32, id_width=8)
                self.port = LiteDRAMNativePort("both", 20, data_width)
                self.dram = LiteDRAMNativePort("both", 20, 128)
                self.submodules.converter = LiteDRAMNativePortConverter(self.port, self.dram)
                self.submodules.bridge    = LiteDRAMAXI2Native(self.axi, self.port,
                    with_read_modify_write=with_read_modify_write)

        dut      = DUT()
        mem_init = [0x0f0e0d0c_0b0a0908_07060504_03020100 + i*(1 << 124) for i in range(8)]
        mem      = DRAMMemory(128, 32, init=mem_init)
        done     = []

        def generator():
            yield dut.axi.aw.valid.eq(1)
            yield dut.axi.aw.addr.eq(addr)
            yield dut.axi.aw.burst.eq(BURST_INCR)
            yield dut.axi.aw.len.eq(len(beats) - 1)
            yield dut.axi.aw.size.eq(log2_int(data_width//8))
            yield
            while not (yield dut.axi.aw.ready):
                yield
            yield dut.axi.aw.valid.eq(0)
            for i, (data, strb) in enumerate(beats):
                yield dut.axi.w.valid.eq(1)
                yield dut.axi.w.data.eq(data)
                yield dut.axi.w.strb.eq(strb)
                yield dut.axi.w.last.eq(i == len(beats) - 1)
                yield
                while not (yield dut.axi.w.ready):
                    yield
            yield dut.axi.w.valid.eq(0)
            yield dut.axi.b.ready.eq(1)
            yield
            while not (yield dut.axi.b.valid):
                yield
            # The final write must already be visible at the B handshake.
            done.append(True)

        run_simulation(dut, [
            generator(),
            mem.read_handler(dut.dram),
            write_handler(mem, dut.dram),
            timeout_generator(2000),
        ])
        self.assertTrue(done)
        return mem.mem, mem_init

    def _axi2native_rmw_burst_check(self, data_width, beats, addr=0x40):
        # Expected memory, byte by byte (128-bit words, little endian lanes).
        mem, mem_init = self._axi2native_rmw_burst(data_width, beats, addr)
        expected = bytearray(b"".join(word.to_bytes(16, "little") for word in mem_init))
        expected += bytes(len(mem)*16 - len(expected))
        nbytes = data_width//8
        for i, (data, strb) in enumerate(beats):
            for n in range(nbytes):
                if (strb >> n) & 1:
                    expected[addr + i*nbytes + n] = (data >> 8*n) & 0xff
        self.assertEqual(
            [word.to_bytes(16, "little") for word in mem],
            [bytes(expected[i*16:(i + 1)*16]) for i in range(len(mem))])

    def test_axi2native_cross_port_visibility(self):
        # Issue #519: a read on another port immediately after B must see both wide words.
        class SmallDDR3(MT41K128M16):
            nrows, ncols = 16, 128

        dut = Module()
        module = SmallDDR3(100e6, "1:4")
        module.geom_settings.addressbits = 11 # Keep A10 for precharge-all.
        dut.submodules.phy = SDRAMPHYModel(module, data_width=16, clk_freq=100e6, verbosity=0)
        dut.submodules.ctrl = LiteDRAMController(dut.phy.settings, module.geom_settings,
            module.timing_settings, 100e6)
        dut.comb += dut.ctrl.dfi.connect(dut.phy.dfi)
        dut.submodules.crossbar = LiteDRAMCrossbar(dut.ctrl.interface)
        writer, reader = [LiteDRAMAXIPort(data_width=64, address_width=32, id_width=8) for _ in range(2)]
        for axi in [writer, reader]:
            dut.submodules += LiteDRAMAXI2Native(axi, dut.crossbar.get_port(data_width=64), w_buffer_depth=4)

        def send(channel):
            yield channel.valid.eq(1)
            yield
            while not (yield channel.ready):
                yield
            yield channel.valid.eq(0)

        def generator():
            for channel in [writer.aw, reader.ar]:
                yield channel.addr.eq(0x5c88) # Last 64-bit lane of a 128-bit word.
                yield channel.size.eq(3)
                yield channel.burst.eq(BURST_INCR)
                yield channel.len.eq(1)
            yield from send(writer.aw)
            values = [0x12345678, 0xabcdef01]
            for i, value in enumerate(values):
                yield writer.w.data.eq(value)
                yield writer.w.strb.eq(0xff)
                yield writer.w.last.eq(i == 1)
                yield from send(writer.w)
            yield writer.b.ready.eq(1)
            yield
            while not (yield writer.b.valid):
                yield
            yield from send(reader.ar)
            yield reader.r.ready.eq(1)
            for i, value in enumerate(values):
                yield
                while not (yield reader.r.valid):
                    yield
                self.assertEqual((yield reader.r.data), value)
                self.assertEqual((yield reader.r.last), i == 1)

        run_simulation(dut, [generator(), timeout_generator(1000)])

    def test_axi2native_write_response_up_converted(self):
        # A buffered destination can take data while the command is stalled.
        @passive
        def data_first(mem, port):
            while True:
                yield port.wdata.ready.eq(1)
                yield
                while not (yield port.wdata.valid):
                    yield
                data = (yield port.wdata.data)
                we   = (yield port.wdata.we)
                yield port.wdata.ready.eq(0)
                for _ in range(4):
                    yield
                yield port.cmd.ready.eq(1)
                yield
                self.assertTrue((yield port.cmd.valid) and (yield port.cmd.we))
                mem._write((yield port.cmd.addr), data, we)
                yield port.cmd.ready.eq(0)

        # A two-beat burst crossing a 128-bit word boundary must wait for both writes.
        for width in [32, 64]:
            for handler in [DRAMMemory.write_handler, data_first]:
                with self.subTest(width=width, handler=handler.__name__):
                    nbytes = width//8
                    strb   = (1 << nbytes) - 1
                    beats  = [(0x12345678, strb), (0xabcdef01, strb)]
                    mem, _ = self._axi2native_rmw_burst(width, beats, addr=0x50 - nbytes,
                        with_read_modify_write=False, write_handler=handler)
                    self.assertEqual(mem[4] >> (128 - width), beats[0][0])
                    self.assertEqual(mem[5] & (2**width - 1), beats[1][0])

    def test_axi2native_rmw_burst_up_converted(self):
        # A partial beat that isn't the last of its burst used to hang: its read stayed in the
        # up-converter, which was waiting for the next beats of a word to gather.
        for data_width, full in [(32, 0xf), (64, 0xff)]:
            data = [0xa0a1a2a3_a4a5a6a7_a8a9aaab_acadaeaf >> (128 - data_width) ^ i for i in range(6)]
            patterns = {
                "all partial"       : [0x1, 0x2, 0x4, 0x8],
                "partial then full" : [0x1, full, full, full],
                "full then partial" : [full, full, full, 0x8],
                "full burst"        : [full, full],
                "across words"      : [0x1, full, 0x2, full, 0x4, 0x8],
            }
            for name, strbs in patterns.items():
                with self.subTest(data_width=data_width, pattern=name):
                    self._axi2native_rmw_burst_check(data_width, list(zip(data, strbs)))

    def test_axi2native_rmw_burst_same_width(self):
        # Reference without up-conversion.
        data = [0xa0a1a2a3_a4a5a6a7_a8a9aaab_acadaeaf ^ i for i in range(4)]
        self._axi2native_rmw_burst_check(128, list(zip(data, [0x1, 0xffff, 0x8000, 0x00f0])))

    # Now let's stress things a bit... :)
    def test_axi2native_random_all(self):
        self._test_axi2native(
            simultaneous_writes_reads=True,
            id_rand_enable  = True,
            len_rand_enable = True,
            aw_valid_random = 50,
            w_ready_random  = 50,
            b_ready_random  = 50,
            w_valid_random  = 50,
            ar_valid_random = 90,
            r_valid_random  = 90,
            r_ready_random  = 90
        )
