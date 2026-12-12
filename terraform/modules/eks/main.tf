# EKS with managed add-ons and two managed node groups (On-Demand, AL2023).
#
# Access: API authentication mode, access entries (cluster admin) for the identity that
# applies and any listed; the public endpoint from public_access_cidrs, and a private
# endpoint so the nodes reach the API inside the VPC.
#
# Nodes: a launch template per group, with a nodeadm NodeConfig (maxPods), IMDSv2 with a
# hop limit of 1 (pods can't borrow the node's role: they use Pod Identity), and an
# encrypted gp3 root volume. No EBS CSI driver: nothing in the cluster uses volumes.

resource "aws_eks_cluster" "this" {
  name     = var.name
  version  = var.kubernetes_version
  role_arn = var.cluster_role_arn

  # the add-ons below are managed add-ons, pinned; EKS installs no unmanaged copies
  bootstrap_self_managed_addons = false

  access_config {
    authentication_mode                         = "API"
    bootstrap_cluster_creator_admin_permissions = false # the access entry below instead
  }

  vpc_config {
    subnet_ids              = var.subnet_ids
    endpoint_public_access  = true
    public_access_cidrs     = var.public_access_cidrs
    endpoint_private_access = true
  }

  upgrade_policy {
    support_type = "STANDARD" # never slide into extended support (not on the sandbox's list)
  }
}

resource "aws_eks_access_entry" "admin" {
  for_each      = var.admin_principal_arns
  cluster_name  = aws_eks_cluster.this.name
  principal_arn = each.value
}

resource "aws_eks_access_policy_association" "admin" {
  for_each      = aws_eks_access_entry.admin
  cluster_name  = aws_eks_cluster.this.name
  principal_arn = each.value.principal_arn
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
  access_scope {
    type = "cluster"
  }
}

# --- add-ons --------------------------------------------------------------------------

locals {
  # installed before the nodes (they need the CNI to become Ready) and after them
  # (Deployments, which need nodes to become healthy)
  addons_before_nodes = ["vpc-cni", "kube-proxy", "eks-pod-identity-agent"]
  addons_after_nodes  = ["coredns", "metrics-server"]
  addon_config = {
    # prefix delegation: a /28 per ENI slot, so pods aren't limited by the t3.medium's
    # 17 secondary IPs (maxPods is set on the kubelet instead)
    vpc-cni = jsonencode({ env = { ENABLE_PREFIX_DELEGATION = "true", WARM_PREFIX_TARGET = "1" } })
  }
  addons = { for k, v in var.addon_versions : k => v if v != null }
}

data "aws_eks_addon_version" "default" {
  for_each           = { for k, v in local.addons : k => v if v == "" }
  addon_name         = each.key
  kubernetes_version = aws_eks_cluster.this.version
  most_recent        = false # EKS's default for this Kubernetes version
}

locals {
  addon_version = {
    for k, v in local.addons : k => (v == "" ? data.aws_eks_addon_version.default[k].version : v)
  }
}

resource "aws_eks_addon" "before_nodes" {
  for_each                    = { for k, v in local.addon_version : k => v if contains(local.addons_before_nodes, k) }
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = each.key
  addon_version               = each.value
  configuration_values        = lookup(local.addon_config, each.key, null)
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"
}

resource "aws_eks_addon" "after_nodes" {
  for_each                    = { for k, v in local.addon_version : k => v if contains(local.addons_after_nodes, k) }
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = each.key
  addon_version               = each.value
  configuration_values        = lookup(local.addon_config, each.key, null)
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"
  depends_on                  = [aws_eks_node_group.this]
}

# --- nodes ----------------------------------------------------------------------------

resource "aws_launch_template" "node" {
  for_each    = var.node_groups
  name_prefix = "${var.name}-${each.key}-"

  # merged by EKS with its own NodeConfig (cluster name, endpoint, CA)
  user_data = base64encode(<<-EOT
    MIME-Version: 1.0
    Content-Type: multipart/mixed; boundary="//"

    --//
    Content-Type: application/node.eks.aws

    ---
    apiVersion: node.eks.aws/v1alpha1
    kind: NodeConfig
    spec:
      kubelet:
        config:
          maxPods: ${var.max_pods}

    --//--
  EOT
  )

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = var.root_volume_gb
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  tag_specifications {
    resource_type = "instance"
    tags          = merge(var.instance_tags, { Name = "${var.name}-${each.key}" })
  }
  tag_specifications {
    resource_type = "volume"
    tags          = merge(var.instance_tags, { Name = "${var.name}-${each.key}" })
  }
}

resource "aws_eks_node_group" "this" {
  for_each        = var.node_groups
  cluster_name    = aws_eks_cluster.this.name
  node_group_name = each.key
  node_role_arn   = var.node_role_arn
  subnet_ids      = var.subnet_ids
  ami_type        = "AL2023_x86_64_STANDARD"
  capacity_type   = "ON_DEMAND"
  instance_types  = [each.value.instance_type]
  labels          = each.value.labels

  launch_template {
    id      = aws_launch_template.node[each.key].id
    version = aws_launch_template.node[each.key].latest_version
  }

  scaling_config {
    desired_size = each.value.size
    min_size     = each.value.size
    max_size     = each.value.size
  }

  update_config {
    max_unavailable = 1
  }

  dynamic "taint" {
    for_each = each.value.taints
    content {
      key    = taint.value.key
      value  = taint.value.value
      effect = taint.value.effect
    }
  }

  depends_on = [aws_eks_addon.before_nodes]
}

# --- EKS Pod Identity -----------------------------------------------------------------

resource "aws_eks_pod_identity_association" "this" {
  for_each        = var.pod_identities
  cluster_name    = aws_eks_cluster.this.name
  namespace       = split("/", each.key)[0]
  service_account = split("/", each.key)[1]
  role_arn        = each.value
}
