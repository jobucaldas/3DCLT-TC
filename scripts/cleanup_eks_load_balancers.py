"""Release Kubernetes-created load balancers before Terraform destroys the VPC.

Run from the initialized infrastructure Terraform directory. AWS resources are
selected using BOTH the VPC ID in state and Kubernetes ownership tags. Never
delete arbitrary ENIs, addresses, NAT gateways, or Terraform-managed resources.
"""

import argparse
import json
import subprocess
import time


def run(command):
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{' '.join(command[:3])}: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def resources(module):
    yield from module.get("resources", [])
    for child in module.get("child_modules", []):
        yield from resources(child)


def owned(tags, cluster):
    tags = {item["Key"]: item["Value"] for item in tags}
    return (
        tags.get(f"kubernetes.io/cluster/{cluster}") in ("owned", "shared")
        and tags.get("kubernetes.io/service-name")
        == "ingress-nginx/ingress-nginx-controller"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", choices=["prod"], required=True)
    parser.add_argument("--region", required=True)
    args = parser.parse_args()
    cluster = f"togglemaster-{args.environment}-eks"
    state = run(["terraform", "show", "-json"])
    vpcs = [
        item["values"] for item in resources(state.get("values", {}).get("root_module", {}))
        if item.get("address") == "module.vpc.aws_vpc.main"
    ]
    if not vpcs:
        print("No project VPC in Terraform state; no load balancer cleanup needed.")
        return
    if len(vpcs) != 1:
        raise RuntimeError("Expected exactly one project VPC in Terraform state.")
    vpc_id = vpcs[0]["id"]

    def aws(*command):
        return run(["aws", *command, "--region", args.region, "--output", "json", "--no-cli-pager"])

    live_vpc = aws("ec2", "describe-vpcs", "--filters", f"Name=vpc-id,Values={vpc_id}")["Vpcs"]
    if not live_vpc:
        print(f"VPC {vpc_id} already deleted; Terraform will refresh its state.")
        return
    tags = {tag["Key"]: tag["Value"] for tag in live_vpc[0].get("Tags", [])}
    if tags.get("Name") != f"togglemaster-{args.environment}-vpc":
        raise RuntimeError("VPC Name tag does not match the selected project/environment.")

    # A missing cluster is expected after a partial infrastructure destroy.
    # Authorization/network failures must not be treated as a missing cluster.
    try:
        aws("eks", "describe-cluster", "--name", cluster)
    except RuntimeError as error:
        if "ResourceNotFoundException" not in str(error):
            raise
        print("EKS already deleted; recovering tagged orphan load balancers.")
    else:
        subprocess.run(["aws", "eks", "update-kubeconfig", "--name", cluster,
                        "--region", args.region, "--no-cli-pager"], check=True)
        app = run(["kubectl", "get", "application", "ingress-nginx", "-n",
                   f"argocd-{args.environment}", "--ignore-not-found", "-o", "json"])
        if app:
            run(["kubectl", "patch", "application", "ingress-nginx", "-n",
                 f"argocd-{args.environment}", "--type=merge", "-p",
                 '{"spec":{"syncPolicy":{"automated":null}}}', "-o", "json"])
        # The app destroy has already removed the parent Applications. Disable
        # the remaining ingress child before removing its Service to prevent recreation.
        subprocess.run(["kubectl", "delete", "service", "ingress-nginx-controller",
                        "-n", "ingress-nginx", "--ignore-not-found", "--wait=true",
                        "--timeout=600s"], check=True)

    selected = []
    security_groups = set()
    for service, key in (("elb", "LoadBalancerDescriptions"), ("elbv2", "LoadBalancers")):
        for lb in aws(service, "describe-load-balancers")[key]:
            if lb.get("VPCId", lb.get("VpcId")) != vpc_id:
                continue
            identifier = lb.get("LoadBalancerArn", lb["LoadBalancerName"])
            flag = "--load-balancer-arns" if service == "elbv2" else "--load-balancer-names"
            descriptions = aws(service, "describe-tags", flag, identifier)["TagDescriptions"]
            if not descriptions or not owned(descriptions[0].get("Tags", []), cluster):
                print(f"Leaving unrelated/untagged load balancer untouched: {identifier}")
                continue
            selected.append((service, identifier))
            security_groups.update(lb.get("SecurityGroups", []))

    for service, identifier in selected:
        print(f"Deleting Kubernetes ingress load balancer in {vpc_id}: {identifier}")
        flag = "--load-balancer-arn" if service == "elbv2" else "--load-balancer-name"
        try:
            aws(service, "delete-load-balancer", flag, identifier)
        except RuntimeError as error:
            if "LoadBalancerNotFound" not in str(error):
                raise

    # Poll both APIs: deletion is asynchronous, and the controller may have
    # removed a selected LB between discovery and the delete call.
    deadline = time.monotonic() + 600
    remaining = set(selected)
    while remaining:
        for service, identifier in list(remaining):
            flag = "--load-balancer-arns" if service == "elbv2" else "--load-balancer-names"
            try:
                aws(service, "describe-load-balancers", flag, identifier)
            except RuntimeError as error:
                if "LoadBalancerNotFound" not in str(error):
                    raise
                remaining.remove((service, identifier))
        if remaining:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Timed out waiting for load balancers: {remaining}")
            print("Waiting for AWS to release the ingress load balancer...")
            time.sleep(15)

    # Classic ELB security groups can outlive their LB if the cluster is gone.
    # Only delete groups from the selected LBs with explicit owned cluster tags.
    for group_id in sorted(security_groups):
        groups = aws("ec2", "describe-security-groups", "--filters",
                     f"Name=group-id,Values={group_id}")["SecurityGroups"]
        if not groups:
            continue
        group = groups[0]
        group_tags = {t["Key"]: t["Value"] for t in group.get("Tags", [])}
        if (group["VpcId"] != vpc_id
                or group_tags.get(f"kubernetes.io/cluster/{cluster}") != "owned"
                or not group["GroupName"].startswith("k8s-elb-")):
            continue
        deadline = time.monotonic() + 300
        while True:
            try:
                aws("ec2", "delete-security-group", "--group-id", group_id)
                break
            except RuntimeError as error:
                if "InvalidGroup.NotFound" in str(error):
                    break
                if "DependencyViolation" not in str(error) or time.monotonic() >= deadline:
                    raise
                print(f"Waiting for ELB network interfaces to release {group_id}...")
                time.sleep(15)
    print("Ingress cleanup complete. Terraform can destroy the remaining infrastructure.")


if __name__ == "__main__":
    main()

