# Overview

A program to launch Elastic Search cluster from already given EC2 instances on AWS, These instances should be assigned in a resource group

## Configuration file

YAML file that contains the characteritics of the cluster to build in a well-organized structure, it should contain:

- Resource group name
- Region
- Internal NLB name to create
- Target group prefix to create
- ACM arn or id to attach to NLB
- Parameter store prefix to use when storing the keys and certificates for nodes.
- Prefix for hostname pattern, e.g. es-node.
- For all resources, list of tags to apply to the resources created by the program

## Resource group

Comprised of EC2 instances with custom tag name and value, this should be a pre-requisite and preflight point to check before wiring up the cluster, this resourve group name could be set up in the configuration file.

## Load Balancer

The program should create **NLB** with a target group and a listener rule to forward the traffic to this target group, once the target group is created, the instances should be added to this target group.

## Elastic Search cluster

These instances should be somehow accessible from the client CLI, they are private, so SSM command must be run first by the program to be able to access these instances using the default SSM user *ssm-user*. The program should install Elastic Search on all nodes, pick one of them randomly to be the leader and attach the others to the first-selected node. Use a custom hostnames for each node read from the configuration file option of hostname prefix, use the hostnames in `elasticsearch.yml` file as well as in the generated certificates for each node, ignore the private IP as altenative hostname in the generated ceritificate because it could be unpredictable. The program should be idempotent, in case of failure in the middle of this process, it should *NEVER* start over, continute from where it left off.

## Bootstrap

The program should have a preflight stage to check all requirements before starts. It should have a timestamped log files to log what is going on while installing the cluster, logging the progress should also be prined on the screen to be visible to the admin. The program should warn if any 2 or more instances in the same *Availability Zone*

## Test

The program should provide a couple of commands to check the cluster health and status.
