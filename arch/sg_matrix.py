#!/usr/bin/env python3
"""真机验收：读取安全组的入站/出站规则矩阵，按 SE-01 / SE-02 断言。

用法:
    python3 arch/sg_matrix.py /tmp/sg.txt
    python3 arch/sg_matrix.py /tmp/sg.txt --region ap-guangzhou

输入文件每行两个字段：安全组名称 安全组ID
依赖 tccli 已配置凭据，且子用户具备 cvm:DescribeSecurityGroupPolicies。
退出码 0 = 全部通过，1 = 有断言不通过。
"""
import json
import subprocess
import sys

REGION = "ap-guangzhou"

# 设计期望的 (入站条数, 出站条数)，来自 arch/topology.yaml
EXPECT = {
    "sg-clb": (1, 1),
    "sg-app": (1, 3),
    "sg-db": (3, 0),
}

EXPECT_TOTAL = sum(a + b for a, b in EXPECT.values())


def fetch(sgid, region):
    proc = subprocess.run(
        ["tccli", "vpc", "DescribeSecurityGroupPolicies",
         "--region", region, "--SecurityGroupId", sgid],
        capture_output=True, text=True)
    blob = proc.stdout if "SecurityGroupPolicySet" in proc.stdout else proc.stderr
    if proc.returncode != 0 or "SecurityGroupPolicySet" not in proc.stdout:
        raise SystemExit("调用失败 (" + sgid + "): " + blob.strip()[:400])
    return json.loads(proc.stdout)["SecurityGroupPolicySet"]


def main():
    args = [a for a in sys.argv[1:]]
    region = REGION
    if "--region" in args:
        i = args.index("--region")
        region = args[i + 1]
        del args[i:i + 2]
    path = args[0] if args else "/tmp/sg.txt"

    groups = [line.split() for line in open(path) if line.strip()]
    if not groups:
        raise SystemExit("没有读到安全组，检查 " + path)

    total = 0
    bad_open, naked, shape_fail = [], [], []

    for name, sgid in groups:
        d = fetch(sgid, region)
        ing = d.get("Ingress") or []
        egr = d.get("Egress") or []
        total += len(ing) + len(egr)
        print("")
        print(name + "  " + sgid)
        for label, rules in (("Ingress", ing), ("Egress", egr)):
            print("  %s %d 条" % (label, len(rules)))
            for r in rules:
                src = r.get("CidrBlock") or r.get("SecurityGroupId") or "-"
                print("    %-4s%-7s%-14s%s" % (
                    r.get("Protocol"), str(r.get("Port")), src, r.get("Action")))
                if r.get("CidrBlock") == "0.0.0.0/0" and str(r.get("Port")) != "443":
                    bad_open.append(name + ":" + str(r.get("Port")))
                if r.get("CidrBlock") and r["CidrBlock"] != "0.0.0.0/0":
                    naked.append(name + "->" + r["CidrBlock"])
        want = EXPECT.get(name)
        if want and (len(ing), len(egr)) != want:
            shape_fail.append("%s 期望 %s 实际 %s" %
                              (name, want, (len(ing), len(egr))))

    print("")
    print("-" * 48)
    print("规则总数              : %d (期望 %d)" % (total, EXPECT_TOTAL))
    print("SE-01 公网仅 443      : %s" %
          ("PASS" if not bad_open else "FAIL " + str(bad_open)))
    print("SE-02 内网用 sg 引用   : %s" %
          ("PASS" if not naked else "FAIL 裸CIDR " + str(naked)))
    if shape_fail:
        print("规则形状              : FAIL " + "; ".join(shape_fail))
    else:
        print("规则形状              : PASS")

    ok = (total == EXPECT_TOTAL) and not bad_open and not naked and not shape_fail
    print("结果                  : " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
