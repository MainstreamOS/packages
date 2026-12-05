# mainstream-performance

The optional Mainstream OS performance kernel: the `mainstream` kernel plus CachyOS's performance patches and the BORE scheduler, built with Clang ThinLTO, -O3 and AutoFDO and Propeller profiles for x86-64-v3, at 1000 Hz with full tickless and full preemption. It needs a CPU with AVX2. It is installed from Settings > Gaming, built and boot-tested in this repository's CI, and published in `[mainstream]`.

Source: the `mainstream-performance-<version>` tags of [MainstreamOS/linux](https://github.com/MainstreamOS/linux).

## Credits

Mainstream's kernels incorporate patches, drivers, and packaging work from:

- **[BORE](https://github.com/firelzrd/bore-scheduler)** by Masahito Suzuki: the burst-oriented CPU scheduler.
- **[CachyOS](https://github.com/CachyOS/linux-cachyos)**: performance patches, compiler and LTO tuning, and hardware fixes.
- **[t2linux](https://github.com/t2linux/linux-t2-patches)**: patches for Intel Macs with the Apple T2 chip.
- **[Omarchy](https://github.com/omacom/omarchy-pkgs)**: additional hardware fixes.
- **[Asahi Linux](https://github.com/AsahiLinux/linux)**: Apple hardware drivers.
- **[Arch Linux](https://gitlab.archlinux.org/archlinux/packaging/packages/linux)**: the base kernel, its configuration and its packaging.
