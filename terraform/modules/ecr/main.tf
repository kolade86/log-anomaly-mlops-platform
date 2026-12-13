# Immutable tags (an image tag is a git SHA and means one image forever), scan on push,
# and force_delete so `terraform destroy` removes repositories that still hold images.

resource "aws_ecr_repository" "this" {
  for_each             = toset(var.repositories)
  name                 = each.value
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
  encryption_configuration {
    encryption_type = "AES256"
  }
}

# Only tagged images count: the SBOMs the images workflow attaches are untagged OCI
# referrers (their subject is the image), which ECR expires within 24 hours of their
# image. Counted with all images (tagStatus any) they would take places among the 10, and
# an SBOM could be expired before its image.
resource "aws_ecr_lifecycle_policy" "this" {
  for_each   = aws_ecr_repository.this
  repository = each.value.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "keep the 10 newest tagged images (their SBOM referrers go with them)"
      selection = {
        tagStatus      = "tagged"
        tagPatternList = ["*"]
        countType      = "imageCountMoreThan"
        countNumber    = 10
      }
      action = { type = "expire" }
    }]
  })
}
