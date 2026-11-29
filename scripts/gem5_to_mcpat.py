"""
[usage]:
python3 Gem5ToMcPAT-Parser.py -c ../m5out/config.json -s ../m5out/stats.txt -t template.xml

# Tested
python 3.6.9
python 3.8.5

"""
import argparse
import sys
import json
import re
from xml.etree import ElementTree as ET
from xml.dom import minidom
import copy
import types
import logging
import math


def prettify(elem):
    """Return a pretty-printed XML string for the Element.
    """
    rough_string = ET.tostring(elem, 'utf-8')
    reparsed = minidom.parseString(rough_string)
    return reparsed.toprettyxml(indent="  ")


def create_parser():
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Gem5 to McPAT parser")

    parser.add_argument(
        '--config', '-c', type=str, required=True,
        metavar='PATH',
        help="Input config.json from Gem5 output.")
    parser.add_argument(
        '--stats', '-s', type=str, required=True,
        metavar='PATH',
        help="Input stats.txt from Gem5 output.")
    parser.add_argument(
        '--template', '-t', type=str, required=True,
        metavar='PATH',
        help="Template XML file")
    parser.add_argument(
        '--output', '-o', type=argparse.FileType('w'), default="mcpat-in.xml",
        metavar='PATH',
        help="Output file for McPAT input in XML format (default: mcpat-in.xml)")

    return parser


class PIParser(ET.TreeBuilder):
    def __init__(self, *args, **kwargs):
        # call init of superclass and pass args and kwargs
        super(PIParser, self).__init__(*args, **kwargs)

        self.CommentHandler = self.comment
        self.ProcessingInstructionHandler = self.pi
        self.start("document", {})

    def close(self):
        self.end("document")
        return ET.TreeBuilder.close(self)

    def comment(self, data):
        self.start(ET.Comment, {})
        self.data(data)
        self.end(ET.Comment)

    def pi(self, target, data):
        self.start(ET.PI, {})
        self.data(target + " " + data)
        self.end(ET.PI)


def parse(source):
    parser = ET.XMLParser(target=PIParser())
    return ET.parse(source, parser=parser)


def readStatsFile(statsFile):
    global stats
    stats = {}
    F = open(statsFile)
    ignores = re.compile(r'^---|^$')
    statLine = re.compile(
        r'([a-zA-Z0-9_\.:-]+)\s+([-+]?[0-9]+\.[0-9]+|[-+]?[0-9]+|nan|inf)')
    count = 0
    for line in F:
        # ignore empty lines and lines starting with "---"
        if not ignores.match(line):
            count += 1
            statKind = statLine.match(line).group(1)
            statValue = statLine.match(line).group(2)
            if statValue == 'nan':
                logging.warning("%s is nan. Setting it to 0" % statKind)
                statValue = '0'
            stats[statKind] = statValue
    F.close()


def readConfigFile(configFile):
    global config
    F = open(configFile)
    config = json.load(F)
    # print config
    # print config["system"]["membus"]
    # print config["system"]["cpu"][0]["clock"]
    F.close()


def readMcpatFile(templateFile):
    global templateMcpat
    templateMcpat = parse(templateFile)
    # ET.dump(templateMcpat)


def prepareTemplate(outputFile):
    # gem5 emits config["system"]["cpu"] as either a list (SMP/multicore)
    # or a dict (single-CPU systems like our SE-mode c906). Normalize.
    cpus = config["system"]["cpu"]
    if isinstance(cpus, dict):
        cpus = [cpus]
    config["system"]["cpu"] = cpus
    numCores = len(cpus)
    privateL2 = 'l2cache' in cpus[0].keys()
    sharedL2 = 'l2' in config["system"].keys()

    if privateL2:
        numL2 = numCores
    elif sharedL2:
        numL2 = 1
    else:
        numL2 = 0
    elemCounter = 0
    root = templateMcpat.getroot()
    for child in root[0][0]:
        elemCounter += 1  # to add elements in correct sequence

        if child.attrib.get("name") == "number_of_cores":
            child.attrib['value'] = str(numCores)
        if child.attrib.get("name") == "number_of_L2s":
            child.attrib['value'] = str(numL2)
        if child.attrib.get("name") == "Private_L2":
            if sharedL2:
                Private_L2 = str(0)
            else:
                Private_L2 = str(1)
            child.attrib['value'] = Private_L2
        temp = child.attrib.get('value')

        # to consider all the cpus in total cycle calculation
        if isinstance(temp, str) and "cpu." in temp and temp.split('.')[0] == "stats":
            value = "(" + temp.replace("cpu.", "cpu0.") + ")"
            for i in range(1, numCores):
                value = value + \
                    " + (" + temp.replace("cpu.", "cpu"+str(i)+".") + ")"
            child.attrib['value'] = value

        # remove a core template element and replace it with number of cores template elements
        if child.attrib.get("name") == "core":
            coreElem = copy.deepcopy(child)
            coreElemCopy = copy.deepcopy(coreElem)
            for coreCounter in range(numCores):
                coreElem.attrib["name"] = "core" + str(coreCounter)
                coreElem.attrib["id"] = "system.core" + str(coreCounter)
                for coreChild in coreElem:
                    childId = coreChild.attrib.get("id")
                    childValue = coreChild.attrib.get("value")
                    childName = coreChild.attrib.get("name")
                    if isinstance(childName, str) and childName == "x86":
                        if config["system"]["cpu"][coreCounter]["isa"][0]["type"] == "X86ISA":
                            childValue = "1"
                        else:
                            childValue = "0"
                    if isinstance(childId, str) and "core" in childId:
                        childId = childId.replace(
                            "core", "core" + str(coreCounter))
                    if isinstance(childValue, str) and "cpu." in childValue and "stats" in childValue.split('.')[0]:
                        childValue = childValue.replace(
                            "cpu.", "cpu" + str(coreCounter) + ".")
                    if isinstance(childValue, str) and "cpu." in childValue and "config" in childValue.split('.')[0]:
                        childValue = childValue.replace(
                            "cpu.", "cpu." + str(coreCounter) + ".")
                    if len(list(coreChild)) != 0:
                        for level2Child in coreChild:
                            level2ChildValue = level2Child.attrib.get("value")
                            if isinstance(level2ChildValue, str) and "cpu." in level2ChildValue and "stats" in level2ChildValue.split('.')[0]:
                                level2ChildValue = level2ChildValue.replace(
                                    "cpu.", "cpu" + str(coreCounter) + ".")
                            if isinstance(level2ChildValue, str) and "cpu." in level2ChildValue and "config" in level2ChildValue.split('.')[0]:
                                level2ChildValue = level2ChildValue.replace(
                                    "cpu.", "cpu." + str(coreCounter) + ".")
                            level2Child.attrib["value"] = level2ChildValue
                    if isinstance(childId, str):
                        coreChild.attrib["id"] = childId
                    if isinstance(childValue, str):
                        coreChild.attrib["value"] = childValue
                root[0][0].insert(elemCounter, coreElem)
                coreElem = copy.deepcopy(coreElemCopy)
                elemCounter += 1
            root[0][0].remove(child)
            elemCounter -= 1

        # # remove a L2 template element and replace it with the private L2 template elements
        # if child.attrib.get("name") == "L2.shared":
        #     print child
        #     if sharedL2:
        #         child.attrib["name"] = "L20"
        #         child.attrib["id"] = "system.L20"
        #     else:
        #         root[0][0].remove(child)

        # remove a L2 template element and replace it with number of L2 template elements
        if child.attrib.get("name") == "L2":
            if privateL2:
                l2Elem = copy.deepcopy(child)
                l2ElemCopy = copy.deepcopy(l2Elem)
                for l2Counter in range(numL2):
                    l2Elem.attrib["name"] = "L2" + str(l2Counter)
                    l2Elem.attrib["id"] = "system.L2" + str(l2Counter)
                    for l2Child in l2Elem:
                        childValue = l2Child.attrib.get("value")
                        if isinstance(childValue, str) and "cpu." in childValue and "stats" in childValue.split('.')[0]:
                            childValue = childValue.replace(
                                "cpu.", "cpu" + str(l2Counter) + ".")
                        if isinstance(childValue, str) and "cpu." in childValue and "config" in childValue.split('.')[0]:
                            childValue = childValue.replace(
                                "cpu.", "cpu." + str(l2Counter) + ".")
                        if isinstance(childValue, str):
                            l2Child.attrib["value"] = childValue
                    root[0][0].insert(elemCounter, l2Elem)
                    l2Elem = copy.deepcopy(l2ElemCopy)
                    elemCounter += 1
                root[0][0].remove(child)
            else:
                child.attrib["name"] = "L20"
                child.attrib["id"] = "system.L20"
                for l2Child in child:
                    childValue = l2Child.attrib.get("value")
                    if isinstance(childValue, str) and "cpu.l2cache." in childValue:
                        childValue = childValue.replace("cpu.l2cache.", "l2.")

    prettify(root)
    # templateMcpat.write(outputFile)


def getConfValue(confStr):
    spltConf = re.split(r'\.', confStr)
    currConf = config
    currHierarchy = ""
    for x in spltConf:
        currHierarchy += x
        # gem5 v23 wraps several object lists as singletons (e.g. cpu = [cpu_dict]).
        # If the next path step would address a dict key but currConf is a
        # singleton list, auto-unwrap.
        if (
            isinstance(currConf, list)
            and len(currConf) == 1
            and isinstance(currConf[0], dict)
            and not x.isdigit()
        ):
            currConf = currConf[0]
        # If we hit a None or a non-traversable scalar mid-path, return 0 as
        # a soft default — McPAT templates often reference optional sub-objects
        # (e.g. branchPred=None on a SimpleCPU).
        if currConf is None:
            return 0
        if x.isdigit():
            currConf = currConf[int(x)]
        elif x in currConf:
            # if isinstance(currConf, types.ListType):
            #     #this is mostly for system.cpu* as system.cpu is an array
            #     #This could be made better
            #     if x not in currConf[0]:
            #         print "%s does not exist in config" % currHierarchy
            #     else:
            #         currConf = currConf[0][x]
            # else:
            #         print "***WARNING: %s does not exist in config.***" % currHierarchy
            #         print "\t Please use the right config param in your McPAT template file"
            # else:
            currConf = currConf[x]
        currHierarchy += "."

    logging.info(confStr, currConf)

    # gem5 v23 stores clock_rate as a single-element list (DVFS-ready);
    # McPAT templates expect a scalar. Unwrap len==1 lists at the leaf.
    # This is the documented fix for senior's empty-mcpat-in.xml issue.
    if isinstance(currConf, list) and len(currConf) == 1:
        currConf = currConf[0]

    return currConf


def dumpMcpatOut(outFile):
    """
    outfile: file reference to "mcpat-in.xml"
    """

    rootElem = templateMcpat.getroot()
    configMatch = re.compile(r'config\.([][a-zA-Z0-9_:\.]+)')
    # replace params with values from the GEM5 config file

    for param in rootElem.iter('param'):
        name = param.attrib['name']
        value = param.attrib['value']

        # if there is a config in this attrib
        if 'config' in value:
            allConfs = configMatch.findall(value)

            for conf in allConfs:

                confValue = getConfValue(conf)
                value = re.sub("config." + conf, str(confValue), value)

            if "," in value:
                exprs = re.split(',', value)
                for i in range(len(exprs)):
                    try:
                        exprs[i] = str(eval(exprs[i]))
                    except Exception:
                        logging.warning(
                            "param %r: unresolvable expr %r — leaving literal",
                            name,
                            exprs[i],
                        )
                        # Keep the literal value rather than crashing — McPAT
                        # will read it as-is; better than producing 0-byte XML.

                param.attrib['value'] = ','.join(exprs)
            else:
                try:
                    param.attrib['value'] = str(eval(str(value)))
                except Exception:
                    logging.warning(
                        "param %r: unresolvable expr %r — leaving literal",
                        name,
                        value,
                    )
                    param.attrib['value'] = str(value)

    # replace stats with values from the GEM5 stats file
    statRe = re.compile(r'stats\.([a-zA-Z0-9_:\.]+)')
    for stat in rootElem.iter('stat'):
        name = stat.attrib['name']
        value = stat.attrib['value']
        if 'stats' in value:
            allStats = statRe.findall(value)
            expr = value
            for i in range(len(allStats)):
                # print(allStats[i])
                if allStats[i] in stats:

                    expr = re.sub('stats.%s' %
                                  allStats[i], stats[allStats[i]], expr)
                elif ".cpu0." in allStats[i]:
                    try:
                        cpu_stat = allStats[i].replace(".cpu0.", ".cpu.")
                        expr = re.sub('stats.%s' %
                                      allStats[i], stats[cpu_stat], expr)
                    except KeyError:
                        logging.warning(allStats[i] +
                                        " does not exist in stats" +
                                        "\n\t Maybe invalid stat in McPAT template file")
                else:
                    # expr = re.sub('stats.%s' % allStats[i], str(1), expr)
                    logging.warning(allStats[i] +
                                    " does not exist in stats" +
                                    "\n\t Maybe invalid stat in McPAT template file")

            if 'config' not in expr and 'stats' not in expr:
                stat.attrib['value'] = str(eval(expr))

    # Write out the xml file
    templateMcpat.write(outFile.name)


def render_profile(root, system, counters):
    """Bind typed McPAT components to gem5 objects by their recorded paths."""
    profile = root.attrib.pop("hfim_profile")
    if profile not in ("pi5", "generic"):
        raise ValueError(f"unknown HFIM McPAT profile {profile}")
    cpus = system["cpu"]
    if isinstance(cpus, dict):
        cpus = [cpus]
    if not cpus:
        raise ValueError("McPAT requires at least one simulated CPU")
    private = [cpu.get("l2cache") for cpu in cpus]
    if any(private) and not all(private):
        raise ValueError("mixed private L2 topologies are unsupported")
    shared = system.get("l2") or system.get("l2cache")
    if profile == "pi5":
        if len(cpus) != 4 or not all(private):
            raise ValueError("Pi 5 profile requires four simulated Arm cores with private L2 caches")
        clock = system["clk_domain"]
        period = clock["clock"][0]
        mhz = float(counters["simFreq"]) / float(period) / 1e6
        if not math.isclose(mhz, 2400, rel_tol=0.002):
            raise ValueError("Pi 5 profile requires the modeled 2.4 GHz CPU clock")
        for cpu in cpus:
            if cpu["clk_domain"] != clock["path"]:
                raise ValueError("Pi 5 profile requires CPUs on the modeled clock domain")
            isa = cpu["isa"]
            isa = isa[0] if isinstance(isa, list) else isa
            if isa.get("type") != "ArmISA" or "O3" not in cpu["type"]:
                raise ValueError("Pi 5 profile requires out-of-order Arm CPUs")
            for key, size, assoc in (("icache", 65536, 4), ("dcache", 65536, 4),
                                     ("l2cache", 524288, 8)):
                cache = cpu[key]
                if (int(cache["size"]), int(cache["assoc"])) != (size, assoc):
                    raise ValueError(f"Pi 5 profile requires {size}-byte {assoc}-way {key}")

    def counter(path, *keys, default=None):
        for key in keys:
            field = f"{path}.{key}"
            if field in counters:
                value = float(counters[field])
                if not math.isfinite(value) or value < 0:
                    raise ValueError(f"invalid gem5 counter {field}")
                return value
        if default is None:
            raise ValueError(f"missing gem5 counter {path}.{keys[0]}")
        return default

    def bind(component, cpu_path=None, cache_path=None):
        # gem5 suppresses a cache's zero-valued access histogram on an idle cache.
        if cache_path and not any(key.startswith(cache_path + ".") for key in counters):
            raise ValueError(f"missing gem5 statistics for cache {cache_path}")
        for stat in component.findall("stat"):
            expr = stat.get("value")
            if expr == "stats.cpu.instructions":
                value = counter(cpu_path, "commitStats0.numInsts", "committedInsts",
                                "exec_context.thread_0.numInsts", "numInsts")
            elif expr == "stats.cpu.executed":
                value = counter(cpu_path, "numInsts", "exec_context.thread_0.numInsts",
                                "commitStats0.numInsts", "committedInsts")
            elif expr == "stats.cpu.numCycles":
                value = counter(cpu_path, "numCycles")
            elif expr.startswith("optional.cpu."):
                value = counter(cpu_path, expr[len("optional.cpu."):], default=0)
            elif expr.startswith("stats.cache."):
                kind, event = stat.get("name").split("_")
                total = counter(cache_path, "overall" + event.capitalize() + "::total", default=0)
                writes = counter(cache_path, f"WriteReq.{event}::total", default=0)
                value = writes if kind == "write" else total - writes
                if value < 0:
                    raise ValueError(f"inconsistent cache counters for {cache_path}")
            else:
                continue
            stat.set("value", str(value))

    model = root.find("component")
    cycles = max(counter(cpu["path"], "numCycles") for cpu in cpus)
    if profile == "pi5":
        cycles = float(counters["simTicks"]) / float(period)
    if not math.isfinite(cycles) or cycles <= 0:
        raise ValueError("McPAT requires a positive cycle count")
    model.find("stat[@name='total_cycles']").set("value", str(cycles))
    core = model.find("component[@type='Core']")
    l2 = model.find("component[@type='CacheUnit']")
    model.remove(core)
    model.remove(l2)
    for i, cpu in enumerate(cpus):
        replica = copy.deepcopy(core)
        for component in replica.iter("component"):
            component.set("id", component.get("id").replace("system.core0", f"system.core{i}", 1))
            if component is replica:
                component.set("name", f"core{i}")
                bind(component, cpu_path=cpu["path"])
            elif component.get("type") == "CacheUnit":
                cache = "icache" if component.get("id").endswith(".icache") else "dcache"
                bind(component, cache_path=cpu[cache]["path"])
        model.append(replica)
    for i, cache in enumerate(private if all(private) else ([shared] if shared else [])):
        replica = copy.deepcopy(l2)
        replica.set("id", f"system.L2{i}")
        bind(replica, cache_path=cache["path"])
        model.append(replica)
    return root


def main():
    global args
    parser = create_parser()
    args = parser.parse_args()
    readStatsFile(args.stats)
    readConfigFile(args.config)
    readMcpatFile(args.template)

    root = templateMcpat.getroot()[0]
    if "hfim_profile" in root.attrib:
        rendered = render_profile(root, config["system"], stats)
        ET.ElementTree(rendered).write(args.output.name, encoding="utf-8", xml_declaration=True)
        return

    prepareTemplate(args.output)

    dumpMcpatOut(args.output)


if __name__ == '__main__':
    main()
