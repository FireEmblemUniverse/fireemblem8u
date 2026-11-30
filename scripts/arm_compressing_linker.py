#!/usr/bin/env python3

'''
Rewrite Laqieer's compressing linker to prevent excessive file I/O.

'''

import getopt
import os
import struct
import subprocess
import sys
import time

# ---------------------------------------------------------------- ELF bits

R_ARM_ABS32 = 2
SHT_PROGBITS = 1
SHT_SYMTAB = 2
SHT_STRTAB = 3
SHT_NOBITS = 8
SHT_REL = 9
SHN_UNDEF = 0
SHN_ABS = 0xFFF1
EM_ARM = 40
ET_REL = 1

SECNAME_DEFAULT = ".data"


def cstr(blob, offset):
    end = blob.find(b"\x00", offset)
    if end < 0:
        end = len(blob)
    return blob[offset:end].decode("latin-1")


class Elf32(object):
    """Minimal little-endian ELF32 reader: section table + symbols."""

    def __init__(self, path, blob):
        self.path = path
        self.blob = blob
        if blob[:4] != b"\x7fELF" or blob[4] != 1 or blob[5] != 1:
            raise ValueError("%s: not a little-endian ELF32 file" % path)
        self.e_type, self.e_machine = struct.unpack_from("<HH", blob, 16)
        self.e_shoff, = struct.unpack_from("<I", blob, 32)
        self.e_shentsize, self.e_shnum, self.e_shstrndx = struct.unpack_from("<HHH", blob, 46)
        if self.e_shentsize != 40:
            raise ValueError("%s: unexpected section header size %d"
                             % (path, self.e_shentsize))
        self.sections = []
        for i in range(self.e_shnum):
            off = self.e_shoff + i * self.e_shentsize
            # (name, type, flags, addr, offset, size, link, info, align, entsize)
            self.sections.append(struct.unpack_from("<IIIIIIIIII", blob, off))
        self.shstr = b""
        if self.e_shstrndx < len(self.sections):
            sh = self.sections[self.e_shstrndx]
            self.shstr = blob[sh[4]:sh[4] + sh[5]]

    def section_name(self, index):
        sh = self.sections[index]
        return cstr(self.shstr, sh[0]) if sh[0] < len(self.shstr) else ""

    def find_section(self, name):
        for i in range(1, len(self.sections)):
            if self.section_name(i) == name:
                return i
        return -1

    def section_bytes(self, index):
        sh = self.sections[index]
        if sh[1] == SHT_NOBITS:
            raise ValueError("%s: section %s is NOBITS, no data"
                             % (self.path, self.section_name(index)))
        return self.blob[sh[4]:sh[4] + sh[5]]


def symbol_name(elf, symtab_index, sym_index):
    sym = elf.sections[symtab_index]
    strtab = elf.sections[sym[6]]
    entry = sym[4] + sym_index * 16
    st_name, st_value, st_size, st_info, st_other, st_shndx = \
        struct.unpack_from("<IIIBBH", elf.blob, entry)
    return cstr(elf.blob, strtab[4] + st_name), st_value, st_shndx


def apply_relocations(elf, section_index, buf, labels, base, block_name):
    """Resolve R_ARM_ABS32 in place.  Everything else is a hard error."""
    resolved = 0
    for rel_index in range(1, len(elf.sections)):
        rel = elf.sections[rel_index]
        if rel[1] != SHT_REL or rel[7] != section_index:
            continue
        symtab_index = rel[6]
        count = rel[5] // 8
        for k in range(count):
            r_offset, r_info = struct.unpack_from("<II", elf.blob, rel[4] + k * 8)
            rtype = r_info & 0xFF
            r_sym = r_info >> 8
            if rtype != R_ARM_ABS32:
                raise ValueError(
                    "%s: unsupported relocation type %d at offset 0x%X\n"
                    "Only R_ARM_ABS32 is emulated. Restore the old "
                    "arm_compressing_linker.py if the assets ever produce "
                    "another type." % (block_name, rtype, r_offset))
            name, st_value, st_shndx = symbol_name(elf, symtab_index, r_sym)
            if st_shndx == SHN_UNDEF:
                if name not in labels:
                    raise ValueError(
                        "%s: undefined symbol %r at offset 0x%X "
                        "(is it defined by a *later* block?)"
                        % (block_name, name, r_offset))
                s = labels[name]
            elif st_shndx == section_index:
                s = base + st_value
            else:
                raise ValueError(
                    "%s: symbol %r at offset 0x%X has unsupported section "
                    "index %d" % (block_name, name, r_offset, st_shndx))
            a = struct.unpack_from("<I", buf, r_offset)[0]
            struct.pack_into("<I", buf, r_offset, (s + a) & 0xFFFFFFFF)
            resolved += 1
    return resolved


# ------------------------------------------------------------ writing ELF

def _elf_header(shoff, shnum, shstrndx):
    ident = b"\x7fELF\x01\x01\x01\x00" + b"\x00" * 8
    return ident + struct.pack("<HHIIIIIHHHHHH",
                               ET_REL, EM_ARM, 1, 0, 0, shoff, 0,
                               52, 0, 0, 40, shnum, shstrndx)


def _shdr(name, sh_type, flags, addr, offset, size, link, info, align, entsize):
    return struct.pack("<IIIIIIIIII", name, sh_type, flags, addr, offset,
                       size, link, info, align, entsize)


def write_rel_object(path, blob, section_name):
    """One PROGBITS section, no symbols.  This is what the final ld localises."""
    shstr = b"\x00" + section_name.encode() + b"\x00.shstrtab\x00"
    data_off = 52
    shstr_off = (data_off + len(blob) + 3) & ~3
    shoff = (shstr_off + len(shstr) + 3) & ~3
    shstrtab_name = 1 + len(section_name) + 1

    out = bytearray()
    out += _elf_header(shoff, 3, 2)
    out += blob
    out += b"\x00" * (shstr_off - len(out))
    out += shstr
    out += b"\x00" * (shoff - len(out))
    out += _shdr(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    out += _shdr(1, SHT_PROGBITS, 0x3, 0, data_off, len(blob), 0, 0, 4, 0)
    out += _shdr(shstrtab_name, SHT_STRTAB, 0, 0, shstr_off, len(shstr), 0, 0, 1, 0)

    with open(path, "wb") as f:
        f.write(bytes(out))
    return len(out)


def write_symbol_object(path, labels):
    """Absolute symbols only; consumed by `ld -R` (--just-symbols)."""
    names = list(labels.keys())
    strtab = bytearray(b"\x00")
    entries = [struct.pack("<IIIBBH", 0, 0, 0, 0, 0, 0)]  # STN_UNDEF
    for name in names:
        offset = len(strtab)
        strtab += name.encode("latin-1") + b"\x00"
        entries.append(struct.pack("<IIIBBH", offset, labels[name], 0,
                                   0x10, 0, SHN_ABS))  # GLOBAL NOTYPE ABS

    symtab = b"".join(entries)
    shstr = b"\x00.symtab\x00.strtab\x00.shstrtab\x00"

    sym_off = 52
    str_off = sym_off + len(symtab)
    shstr_off = (str_off + len(strtab) + 3) & ~3
    shoff = (shstr_off + len(shstr) + 3) & ~3
    name_symtab = 1
    name_strtab = 1 + len(b".symtab") + 1
    name_shstr = name_strtab + len(b".strtab") + 1

    out = bytearray()
    out += _elf_header(shoff, 4, 3)
    out += symtab
    out += strtab
    out += b"\x00" * (shstr_off - len(out))
    out += shstr
    out += b"\x00" * (shoff - len(out))
    out += _shdr(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    out += _shdr(name_symtab, SHT_SYMTAB, 0, 0, sym_off, len(symtab),
                 2, 1, 4, 16)
    out += _shdr(name_strtab, SHT_STRTAB, 0, 0, str_off, len(strtab), 0, 0, 1, 0)
    out += _shdr(name_shstr, SHT_STRTAB, 0, 0, shstr_off, len(shstr), 0, 0, 1, 0)

    with open(path, "wb") as f:
        f.write(bytes(out))
    return len(out)


# --------------------------------------------------------------- the packer

def parse_linker_script(filename):
    items = []
    with open(filename, "r") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or line[0] in ("#", " "):
                continue
            if ">" in line:
                obj_sec, comp = line.split(">", 1)
                comp = comp.strip() or None
            else:
                obj_sec, comp = line, None
            obj_sec = obj_sec.strip()
            if "|" in obj_sec:
                obj, sec = obj_sec.split("|", 1)
                obj, sec = obj.strip(), sec.strip()
            else:
                obj, sec = obj_sec, SECNAME_DEFAULT
            items.append((obj, sec, comp))
    return items


def artifact_name(obj, comp):
    if comp is None:
        return obj
    if obj.endswith(".o"):
        return obj + ".bin." + comp
    return obj + "." + comp


def symbol_for(artifact):
    base = os.path.basename(artifact)
    parts = base.split(".")
    if len(parts) >= 2 and parts[1] == "4bpp":
        return parts[0]
    if len(parts) >= 2:
        return parts[0] + "_" + parts[1]
    return parts[0]


def compress(compressor, bin_path, comp_type, debug):
    out_path = bin_path + "." + comp_type
    cmd = [compressor, bin_path, comp_type]
    if compressor.lower().endswith(".py"):
        cmd = [sys.executable] + cmd
    if debug:
        print("    " + " ".join(cmd))
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout.decode("utf-8", "replace"))
        sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
        raise RuntimeError("compressor failed on %s (exit %d)"
                           % (bin_path, proc.returncode))
    if not os.path.exists(out_path):
        raise RuntimeError("compressor did not produce %s" % out_path)
    return out_path


def pack(items, output, base, compressor, debug):
    started = time.time()
    labels = {}
    image = bytearray()
    offset = base
    stats = {"lz": 0, "raw": 0, "script": 0, "relocs": 0}

    total = len(items)

    for index, (obj, section, comp) in enumerate(items):
        art = artifact_name(obj, comp)
        symbol = symbol_for(art)

        if comp is not None and obj.endswith(".o"):
            # A relocated code/data section: emulate R_ARM_ABS32 ourselves.
            elf_blob = open(obj, "rb").read()
            elf = Elf32(obj, elf_blob)
            sec_index = elf.find_section(section)
            if sec_index < 0:
                raise ValueError("%s: section %s not found" % (obj, section))
            buf = bytearray(elf.section_bytes(sec_index))
            stats["relocs"] += apply_relocations(
                elf, sec_index, buf, labels, offset, "%s|%s" % (obj, section))
            bin_path = obj + ".bin"
            with open(bin_path, "wb") as f:
                f.write(bytes(buf))
            lz_path = compress(compressor, bin_path, comp, debug)
            payload = open(lz_path, "rb").read()
            stats["script"] += 1
        else:
            if comp is not None:
                # Pre-existing binary that still needs compression.
                payload = open(compress(compressor, obj, comp, debug), "rb").read()
                stats["lz"] += 1
            else:
                payload = open(art, "rb").read()
                if art.endswith(".lz"):
                    stats["lz"] += 1
                else:
                    stats["raw"] += 1

        if symbol in labels:
            raise ValueError("duplicate symbol %r" % symbol)
        labels[symbol] = offset
        image += payload
        offset += len(payload)

        if debug or (index + 1) % 200 == 0 or index + 1 == total:
            print("  [%4d/%d] 0x%08X  %-8s %s"
                  % (index + 1, total, offset, "+%d" % len(payload), symbol),
                  flush=True)

    if offset % 4:
        raise ValueError("unaligned total size; ld would have inserted "
                         "padding that this packer does not emulate")

    out_dir = os.path.dirname(os.path.abspath(output))
    if out_dir and not os.path.isdir(out_dir):
        os.makedirs(out_dir)

    obj_size = write_rel_object(output, bytes(image), SECNAME_DEFAULT)
    sym_path = output + ".sym.o"
    sym_size = write_symbol_object(sym_path, labels)

    print("  packed %d blocks -> %d bytes (0x%08X-0x%08X)"
          % (total, len(image), base, offset - 1))
    print("  %s: %d bytes, %s: %d bytes (%d symbols)"
          % (output, obj_size, sym_path, sym_size, len(labels)))
    print("  scripts=%d precompressed=%d raw=%d relocations=%d  %.2fs"
          % (stats["script"], stats["lz"], stats["raw"], stats["relocs"],
             time.time() - started))


def main(argv):
    output = "out.o"
    linker_script = "linker_script.txt"
    base = 0
    compressor = "./scripts/compressor.py"
    ld = "arm-none-eabi-ld"       # accepted for compatibility, unused
    objcopy = ""                  # accepted for compatibility, unused
    debug = False
    dependency = False

    try:
        opts, args = getopt.getopt(argv, "ho:l:c:t:b:dm",
                                   ["help", "output=", "script=", "base=",
                                    "ld=", "objcopy=", "compressor=", "debug",
                                    "dependency"])
    except getopt.GetoptError:
        print("Error: wrong option. Use -h for help information.")
        sys.exit(1)

    for opt, arg in opts:
        if opt in ("-h", "--help"):
            print(__doc__)
            sys.exit()
        elif opt in ("-o", "--output"):
            output = arg
        elif opt in ("-t", "--script"):
            linker_script = arg
        elif opt in ("-b", "--base"):
            base = int(arg, 16)
        elif opt in ("-l", "--ld"):
            ld = arg
        elif opt == "--objcopy":
            objcopy = arg
        elif opt in ("-c", "--compressor"):
            compressor = arg
        elif opt in ("-d", "--debug"):
            debug = True
        elif opt in ("-m", "--dependency"):
            dependency = True

    if not os.path.isabs(linker_script) and not os.path.exists(linker_script):
        here = os.path.dirname(os.path.abspath(__file__))
        candidate = os.path.join(here, "..", linker_script)
        if os.path.exists(candidate):
            os.chdir(os.path.normpath(os.path.join(here, "..")))
            print("(chdir to project root: %s)" % os.getcwd(), file=sys.stderr)

    items = parse_linker_script(linker_script)

    if dependency:
        print(" ".join(item[0] for item in items))
        sys.exit()

    if base == 0:
        print("Error: -b <base address> is required", file=sys.stderr)
        sys.exit(1)

    if os.path.exists(output):
        os.remove(output)
    pack(items, output, base, compressor, debug)


if __name__ == "__main__":
    main(sys.argv[1:] if len(sys.argv) > 1 else ["-h"])
