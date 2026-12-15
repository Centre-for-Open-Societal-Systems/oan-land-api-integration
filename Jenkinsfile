// One multibranch job, as oan-pula-integration's and farmer-registry's. Every branch and pull request
// is tested and built. Only develop (not a pull request) goes on to publish the image to ECR and deploy
// it to dev, namespace farmer-services, next to oan-pula-integration and the dev Farmer Registry
// (namespace farmer). The deploy uses the oan-helm chart charts/oan-nrlais-integration and its dev values
// (environments/dev/values/oan-nrlais-integration.yaml), read from oan-helm OAN_HELM_REF.
// What has to exist first is in docs/DEPLOYMENT.md.
pipeline {
    agent any
    options {
        disableConcurrentBuilds()
        timestamps()
        timeout(time: 40, unit: 'MINUTES')
    }
    environment {
        AWS_REGION = 'ap-south-1'
        ECR_REPOSITORY = 'eoan/land-api-integration/land-api-service'
        HELM_RELEASE = 'oan-land-api-integration'
        HELM_NAMESPACE = 'farmer-services'
        KUBECONFIG_CREDENTIAL = 'farmer-dev-kubeconfig'
        // The secret the chart reads its credentials from; CI only ever creates a starter one.
        APP_SECRET = 'oan-land-api-integration'
        // The chart and the dev values live in oan-helm (public), not in this repository.
        OAN_HELM_REPO = 'https://github.com/Centre-for-Open-Societal-Systems/oan-helm.git'
        OAN_HELM_REF = 'main'
        HELM_CHART = 'charts/oan-nrlais-integration'
        HELM_VALUES = 'environments/dev/values/oan-nrlais-integration.yaml'
    }
    stages {
        stage('Test') {
            steps {
                checkout scm
                script {
                    def version = readFile('VERSION').trim()
                    if (!(version ==~ /[0-9]+\.[0-9]+\.[0-9]+.*/)) {
                        error("Could not read the version from VERSION: '${version}'")
                    }
                    def branch = (env.BRANCH_NAME ?: 'local').replaceAll('[^A-Za-z0-9.-]', '-').toLowerCase()
                    // Tags are immutable in ECR: the build number makes each one new.
                    env.IMAGE_TAG = "${version}-${branch}.${env.BUILD_NUMBER}"
                    env.SOURCE_COMMIT = sh(returnStdout: true, script: 'git rev-parse --verify HEAD').trim()
                }
                sh '''
                    set -eu
                    docker build -f ci/test.Dockerfile -t "oan-ci/land-api-tests:$IMAGE_TAG" .
                    docker run --rm "oan-ci/land-api-tests:$IMAGE_TAG"
                '''
            }
        }
        stage('Build') {
            steps {
                sh '''
                    set -eu
                    docker build --label "org.opencontainers.image.revision=$SOURCE_COMMIT" \
                      -t "oan-ci/land-api-service:$IMAGE_TAG" .
                    # The API, the Celery app and the CLI load in the image, offline.
                    docker run --rm --network none --entrypoint python "oan-ci/land-api-service:$IMAGE_TAG" \
                      -c "import api, celery_app, main"
                '''
            }
        }
        stage('Publish') {
            when { allOf { branch 'develop'; not { changeRequest() } } }
            steps {
                withCredentials([[$class: 'AmazonWebServicesCredentialsBinding', credentialsId: 'aws-ecr-creds']]) {
                    script {
                        env.ECR_REGISTRY = sh(returnStdout: true, script: '''
                          set +x
                          account=$(aws sts get-caller-identity --query Account --output text)
                          case "$account" in *[!0-9]*|'') exit 1 ;; esac
                          test "${#account}" = 12
                          printf '%s.dkr.ecr.%s.amazonaws.com' "$account" "$AWS_REGION"
                        ''').trim()
                    }
                    sh '''
                        set -eu
                        set +x
                        export DOCKER_CONFIG
                        DOCKER_CONFIG=$(mktemp -d)
                        trap 'rm -rf "$DOCKER_CONFIG"' EXIT
                        aws ecr get-login-password --region "$AWS_REGION" |
                          docker login --username AWS --password-stdin "$ECR_REGISTRY"
                        python3 ci/ecr_repository.py ensure "$ECR_REPOSITORY"
                        image="$ECR_REGISTRY/$ECR_REPOSITORY:$IMAGE_TAG"
                        docker tag "oan-ci/land-api-service:$IMAGE_TAG" "$image"
                        docker push "$image"
                        digest=$(aws ecr describe-images --region "$AWS_REGION" --repository-name "$ECR_REPOSITORY" \
                          --image-ids "imageTag=$IMAGE_TAG" --query 'imageDetails[0].imageDigest' --output text)
                        echo "published $image ($digest)"
                        printf '%s' "$digest" > .image-digest
                        docker rmi "$image" >/dev/null || true
                    '''
                    script {
                        // The deploy (another agent) pins the image by this digest, as oan-helm does.
                        env.IMAGE_DIGEST = readFile('.image-digest').trim()
                        if (!(env.IMAGE_DIGEST ==~ /sha256:[0-9a-f]{64}/)) {
                            error("Could not read the published image's digest: '${env.IMAGE_DIGEST}'")
                        }
                    }
                }
            }
        }
        stage('Deploy (dev)') {
            when {
                beforeAgent true
                allOf { branch 'develop'; not { changeRequest() } }
            }
            agent { label 'oan-ci-deploy' }
            options { timeout(time: 15, unit: 'MINUTES') }
            steps {
                checkout scm
                withCredentials([file(credentialsId: env.KUBECONFIG_CREDENTIAL, variable: 'KUBECONFIG')]) {
                    sh '''
                        set -eu
                        # The namespace and farmer-ci's access to it already exist for oan-pula-integration
                        # (its ci/k8s/farmer-services-deploy-rbac.yaml). farmer-ci may not read namespaces
                        # at cluster scope, so it looks for the Secret inside it instead.
                        if ! found=$(kubectl get secret "$APP_SECRET" -n "$HELM_NAMESPACE" -o name 2>&1); then
                          case "$found" in
                            *NotFound*)
                              # A first deploy: a starter Secret with what CI can make itself, the
                              # service's own database password and the /v1/lookups key. The pods start;
                              # lookups wait for the NRLAIS and registry keys an administrator adds
                              # (docs/DEPLOYMENT.md), who keeps these values. No value reaches the log.
                              { set +x; } 2>/dev/null
                              echo "Secret $APP_SECRET not found: creating a starter one (NRLAIS and registry keys are added by an administrator)"
                              dir=$(mktemp -d)
                              trap 'rm -rf "$dir"' EXIT
                              random() { head -c 24 /dev/urandom | od -An -tx1 | tr -d '[:space:]'; }
                              random > "$dir/POSTGRES_PASSWORD"
                              random > "$dir/LAND_SVC_LOOKUP_API_KEY"
                              kubectl create secret generic "$APP_SECRET" -n "$HELM_NAMESPACE" \
                                --from-file="$dir/POSTGRES_PASSWORD" --from-file="$dir/LAND_SVC_LOOKUP_API_KEY"
                              set -x
                              ;;
                            *)
                              echo "$found" >&2
                              echo "Cannot read Secret $APP_SECRET in namespace $HELM_NAMESPACE: the namespace or the deployer's access to it is missing, see docs/DEPLOYMENT.md" >&2
                              exit 1
                              ;;
                          esac
                        fi
                        # The chart and its dev values from oan-helm; mapping.yaml stays with the code.
                        oan_helm="$WORKSPACE/.oan-helm"
                        rm -rf "$oan_helm"
                        git clone --quiet --depth 1 --branch "$OAN_HELM_REF" "$OAN_HELM_REPO" "$oan_helm"
                        echo "oan-helm $OAN_HELM_REF at $(git -C "$oan_helm" rev-parse --short HEAD)"
                        if [ ! -f "$oan_helm/$HELM_CHART/Chart.yaml" ] || [ ! -f "$oan_helm/$HELM_VALUES" ]; then
                          echo "oan-helm $OAN_HELM_REF has no $HELM_CHART or $HELM_VALUES yet: merge the oan-helm chart first" >&2
                          exit 1
                        fi
                        helm upgrade --install "$HELM_RELEASE" "$oan_helm/$HELM_CHART" \
                          --namespace "$HELM_NAMESPACE" \
                          -f "$oan_helm/$HELM_VALUES" \
                          --set-file mapping=mapping.yaml \
                          --set image.repository="$ECR_REGISTRY/$ECR_REPOSITORY" \
                          --set image.tag="$IMAGE_TAG" \
                          --set image.digest="$IMAGE_DIGEST" \
                          --wait --timeout 10m
                        kubectl get pods -n "$HELM_NAMESPACE" -l app.kubernetes.io/instance="$HELM_RELEASE" -o wide
                    '''
                }
            }
        }
    }
    post {
        always {
            sh '''
                docker rmi "oan-ci/land-api-tests:$IMAGE_TAG" "oan-ci/land-api-service:$IMAGE_TAG" >/dev/null 2>&1 || true
            '''
        }
    }
}
