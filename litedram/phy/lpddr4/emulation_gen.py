from migen import *
from migen.fhdl import verilog

from litedram.phy.lpddr4.basephy import LPDDR4PHY
from litedram import modules as litedram_modules
from litedram.core.controller import ControllerSettings, LiteDRAMController
from litedram.core.crossbar import LiteDRAMCrossbar
from litedram.phy.utils import Latency


class DummyPads:
    """Minimal dummy pads object to provide bus width to LPDDR4PHY without platform pins."""
    def __init__(self):
        self.dq = Signal(16)

class LPDDR4EmulationController(Module):
    def __init__(self, sys_clk_freq=100e6):

        # Clock domain sys
        # self.clock_domains += ClockDomain("sys")

        # SDRAM Geometry and Timing Settings. 
        # We get things like sdram_module.geom_settings and sdram_module.timing_settings from the SDRAM module.
        self.sdram_module = sdram_module = litedram_modules.MT53E256M16D1(sys_clk_freq, "1:8")

        ser_latency = Latency(sys8x=0)
        des_latency = Latency(sys8x=0)
        pads = DummyPads()

        # PHY, no actual pads, just to get the data width for phy. No ser or des latency. Fabric parallel.
        self.submodules.phy = phy = LPDDR4PHY(
            pads,
            sys_clk_freq=sys_clk_freq,
            ser_latency=ser_latency,
            des_latency=des_latency,
            phytype="LPDDR4EmulationPHY",
            masked_write=True,
        )

        # Controller Settings for LiteDRAMController
        controller_settings = ControllerSettings(
            with_refresh=True,
            with_auto_precharge=False,
        )

        # Controller
        self.submodules.controller = controller = LiteDRAMController(
            phy_settings=phy.settings,
            geom_settings=sdram_module.geom_settings,
            timing_settings=sdram_module.timing_settings,
            clk_freq=sys_clk_freq,
            controller_settings=controller_settings
        )
        # Connect the controller's DFI interface to the PHY's DFI interface directly, no DFIInjector needed for emulation (unlike LiteDRAMCore).
        self.comb += controller.dfi.connect(phy.dfi)

        # Crossbar
        self.submodules.crossbar = crossbar = LiteDRAMCrossbar(controller.interface)
        self.port = port = crossbar.get_port(data_width=256)

        # Flatten the phy out signals to be able to use verilog export since some of them are list of signals.
        # cs is already a signal
        self.cs = phy.out.cs
        
        # ca is a list of signals, 6 bits x 8 phases
        self.ca = Array(Signal(8, name=f"ca_{i}") for i in range(6))
        for i in range(6):
            self.comb += self.ca[i].eq(phy.out.ca[i])
        
        # dmi out is a list of signals, 2 bytes x 16 beats
        self.dmi_out = Signal(32) 
        for byte in range(2):
            for beat in range(16):
                self.comb += self.dmi_out[beat * 2 + byte].eq(phy.out.dmi_o[byte][beat])

        
        # dmi_oe is already a signal
        self.dmi_oe = phy.out.dmi_oe
        
        # dq out is a list of signals, 16 bits x 16 beats
        self.dq_out = Signal(256)
        for bit in range(16):
            for beat in range(16):
                self.comb += self.dq_out[beat * 16 + bit].eq(phy.out.dq_o[bit][beat])

        # dq in is a list of signals, 16 bits x 16 beats
        self.dq_in = Signal(256)
        for bit in range(16):
            for beat in range(16):
                self.comb += phy.out.dq_i[bit][beat].eq(self.dq_in[beat * 16 + bit])

        # dq_oe is already a signal
        self.dq_oe = phy.out.dq_oe



def main():

    dut = LPDDR4EmulationController(sys_clk_freq=100e6)

    ios = {
        # Native LiteDRAMNativePort signals
        dut.port.cmd.we,
        dut.port.cmd.addr,
        dut.port.cmd.valid,
        dut.port.cmd.ready,

        dut.port.wdata.we,
        dut.port.wdata.data,
        dut.port.wdata.valid,
        dut.port.wdata.ready,

        dut.port.rdata.data,
        dut.port.rdata.valid,
        dut.port.rdata.ready,

        # "some" of LPDDR4Output signals
        dut.cs,
        dut.ca[0], dut.ca[1], dut.ca[2], dut.ca[3], dut.ca[4], dut.ca[5],
        dut.dmi_out,
        dut.dmi_oe,
        dut.dq_out,
        dut.dq_in,
        dut.dq_oe,
    }

    verilog_src = verilog.convert(dut, ios, name="lpddr4_emulation_controller", create_clock_domains=True)

    with open("verilog_out/lpddr4_emulation_controller.v", "w") as f:
        f.write(str(verilog_src))

    print("Verilog source code for LPDDR4EmulationController has been generated and saved to lpddr4_emulation_controller.v")


if __name__ == "__main__":
    main()