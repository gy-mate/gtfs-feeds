resource "hcloud_ssh_key" "default" {
  name       = "depot-trips-gtfs"
  public_key = var.ssh_public_key
}

resource "hcloud_network" "cluster" {
  name     = "depot-trips-gtfs"
  ip_range = "10.0.0.0/16"
}

resource "hcloud_network_subnet" "cluster" {
  network_id   = hcloud_network.cluster.id
  type         = "cloud"
  network_zone = "eu-central"
  ip_range     = "10.0.0.0/24"
}

resource "hcloud_placement_group" "cluster" {
  name = "depot-trips-gtfs"
  type = "spread"
}

# SSH and the k3s API. HTTP/HTTPS reach the nodes through the load balancer the
# Hetzner cloud controller creates for ingress-nginx, over the private network,
# which this firewall does not filter.
resource "hcloud_firewall" "cluster" {
  name = "depot-trips-gtfs"

  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "22"
    source_ips = ["0.0.0.0/0", "::/0"]
  }

  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "6443"
    source_ips = ["0.0.0.0/0", "::/0"]
  }
}

# Reserved before the server, so k3s can put it in its API certificate: kubectl reaches the cluster on this address.
resource "hcloud_primary_ip" "master_ipv4" {
  name        = "depot-trips-gtfs-master-ipv4"
  type        = "ipv4"
  location    = var.location
  auto_delete = false
}

resource "hcloud_server" "master" {
  name               = "depot-trips-gtfs-master"
  server_type        = var.server_type
  image              = "debian-13"
  location           = var.location
  ssh_keys           = [hcloud_ssh_key.default.id]
  placement_group_id = hcloud_placement_group.cluster.id
  firewall_ids       = [hcloud_firewall.cluster.id]

  public_net {
    ipv4         = hcloud_primary_ip.master_ipv4.id
    ipv6_enabled = true
  }

  user_data = templatefile("${path.module}/cloud-init/master.yaml.tftpl", {
    k3s_token = var.k3s_token
    public_ip = hcloud_primary_ip.master_ipv4.ip_address
  })

  labels = {
    cluster = "depot-trips-gtfs"
    role    = "master"
  }

  network {
    network_id = hcloud_network.cluster.id
    ip         = "10.0.0.2"
  }

  depends_on = [hcloud_network_subnet.cluster]
}
