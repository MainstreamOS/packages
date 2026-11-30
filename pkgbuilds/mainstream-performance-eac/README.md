# mainstream-performance-eac

The Mainstream OS anti-cheat kernel: `mainstream-performance` with kernel lockdown in integrity mode, enforced module signatures, the BPF LSM, the IOMMU on, kexec off and no hibernation. CI signs the kernel image with Mainstream's Secure Boot signing key, and builds and signs its NVIDIA modules in the same build. It starts from its own signed boot entry, which Settings sets up.

Source: the `mainstream-performance-<version>` tags of [MainstreamOS/linux](https://github.com/MainstreamOS/linux), the same as `mainstream-performance`.

## Credits

Mainstream's kernels incorporate patches, drivers, and packaging work from:

- **[BORE](https://github.com/firelzrd/bore-scheduler)** by Masahito Suzuki: the burst-oriented CPU scheduler.
- **[CachyOS](https://github.com/CachyOS/linux-cachyos)**: performance patches, compiler and LTO tuning, and hardware fixes.
- **[t2linux](https://github.com/t2linux/linux-t2-patches)**: patches for Intel Macs with the Apple T2 chip.
- **[Omarchy](https://github.com/omacom/omarchy-pkgs)**: additional hardware fixes.
- **[Asahi Linux](https://github.com/AsahiLinux/linux)**: Apple hardware drivers.
- **[NVIDIA](https://github.com/NVIDIA/open-gpu-kernel-modules)**: the open GPU kernel modules and the 580xx driver.
- **[Arch Linux](https://gitlab.archlinux.org/archlinux/packaging/packages/linux)**: the base kernel, its configuration and its packaging.
