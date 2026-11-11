# main.tf — Автоматичне розгортання інфраструктури ЛР6 у регіоні us-east-1
terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.0" }
  }
}

provider "aws" {
  region = "us-east-1"
}

variable "db_password" {
  type      = string
  sensitive = true
}

variable "admin_ip_cidr" {
  type    = string
  default = "0.0.0.0/0"
}

data "aws_vpc" "default" {
  default = true
}

# 1. Security Groups (Магазин, Склад, Банк, RDS)
resource "aws_security_group" "shop_sg" {
  name   = "lab6-shop-sg"
  vpc_id = data.aws_vpc.default.id
  ingress { from_port = 8080; to_port = 8080; protocol = "tcp"; cidr_blocks = ["0.0.0.0/0"] }
  ingress { from_port = 22;   to_port = 22;   protocol = "tcp"; cidr_blocks = [var.admin_ip_cidr] }
  egress  { from_port = 0;    to_port = 0;    protocol = "-1";  cidr_blocks = ["0.0.0.0/0"] }
}

resource "aws_security_group" "warehouse_sg" {
  name   = "lab6-warehouse-sg"
  vpc_id = data.aws_vpc.default.id
  ingress { from_port = 8081; to_port = 8081; protocol = "tcp"; security_groups = [aws_security_group.shop_sg.id] }
  ingress { from_port = 22;   to_port = 22;   protocol = "tcp"; cidr_blocks = [var.admin_ip_cidr] }
  egress  { from_port = 0;    to_port = 0;    protocol = "-1";  cidr_blocks = ["0.0.0.0/0"] }
}

resource "aws_security_group" "bank_sg" {
  name   = "lab6-bank-sg"
  vpc_id = data.aws_vpc.default.id
  ingress { from_port = 8082; to_port = 8082; protocol = "tcp"; security_groups = [aws_security_group.shop_sg.id] }
  ingress { from_port = 22;   to_port = 22;   protocol = "tcp"; cidr_blocks = [var.admin_ip_cidr] }
  egress  { from_port = 0;    to_port = 0;    protocol = "-1";  cidr_blocks = ["0.0.0.0/0"] }
}

resource "aws_security_group" "rds_sg" {
  name   = "lab6-rds-sg"
  vpc_id = data.aws_vpc.default.id
  ingress {
    from_port       = 3306
    to_port         = 3306
    protocol        = "tcp"
    security_groups = [aws_security_group.shop_sg.id, aws_security_group.warehouse_sg.id, aws_security_group.bank_sg.id]
  }
}

# 2. Amazon S3 Bucket для чеків замовлень (receipts/<order_id>.json) та бекапів
resource "aws_s3_bucket" "shop_bucket" {
  bucket        = "khnu-lab6-shop-receipts-2026"
  force_destroy = true
}

# 3. Amazon RDS MySQL 8.0 (Single-AZ)
resource "aws_db_instance" "lab6_rds" {
  identifier             = "lab6-mysql-rds"
  engine                 = "mysql"
  engine_version         = "8.0"
  instance_class         = "db.t4g.micro"
  allocated_storage      = 20
  username               = "admin"
  password               = var.db_password
  vpc_security_group_ids = [aws_security_group.rds_sg.id]
  skip_final_snapshot    = true
  publicly_accessible    = false
}

# 4. Три інстанси EC2 (t3.micro, Amazon Linux 2023, LabInstanceProfile)
data "aws_ami" "al2023" {
  most_recent = true
  owners      = ["amazon"]
  filter { name = "name"; values = ["al2023-ami-2023.*-x86_64"] }
}

resource "aws_instance" "warehouse" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t3.micro"
  iam_instance_profile   = "LabInstanceProfile"
  vpc_security_group_ids = [aws_security_group.warehouse_sg.id]
  key_name               = "vockey"
  tags                   = { Name = "Lab6-Warehouse" }
}

resource "aws_instance" "bank" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t3.micro"
  iam_instance_profile   = "LabInstanceProfile"
  vpc_security_group_ids = [aws_security_group.bank_sg.id]
  key_name               = "vockey"
  tags                   = { Name = "Lab6-Bank" }
}

resource "aws_instance" "shop" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t3.micro"
  iam_instance_profile   = "LabInstanceProfile"
  vpc_security_group_ids = [aws_security_group.shop_sg.id]
  key_name               = "vockey"
  tags                   = { Name = "Lab6-Shop-Coordinator" }
}

output "shop_public_url" {
  value = "http://${aws_instance.shop.public_ip}:8080"
}