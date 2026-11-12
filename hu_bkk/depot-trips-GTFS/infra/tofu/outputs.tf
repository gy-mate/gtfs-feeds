output "master_ipv4" {
  value = hcloud_server.master.ipv4_address
}

output "master_private_ip" {
  value = one(hcloud_server.master.network[*].ip)
}

output "network_id" {
  value = hcloud_network.cluster.id
}

output "kubeconfig_hint" {
  description = "How to fetch the cluster's kubeconfig once it is up."
  value = join(" ", [
    "scp root@${hcloud_server.master.ipv4_address}:/etc/rancher/k3s/k3s.yaml ~/.kube/depot-trips-gtfs.yaml",
    "&& sed -i '' 's/127.0.0.1/${hcloud_server.master.ipv4_address}/' ~/.kube/depot-trips-gtfs.yaml",
  ])
}
