pipeline {
	agent any

	options {
		ansiColor('xterm')
		disableConcurrentBuilds()
	}

	environment {
		UV_IMAGE = 'ghcr.io/astral-sh/uv:python3.13-trixie-slim'
		NODE_IMAGE = 'node:24-slim'
	}

	stages {
		stage('Checkout'){
			steps {
				checkout scm
			}
		}
		stage('Get Jenkins home source volume') {
			steps {
				script {
					env.JENKINS_HOME_VOL_SRC = getJenkinsDockerHomeVolumeSource();
				}
			}
		}
		stage('Get package version') {
			steps {
				script {
					PACKAGE_VERSION = sh (
						script: """
						cat pyproject.toml | grep "^version" | sed -e "s/^version = \\"\\([0-9.]\\+\\)\\"/\\1/g"
						""",
						returnStdout: true
					).trim();
					echo "Building v${PACKAGE_VERSION}"
				}
			}
		}
		stage('Lint') {
			steps {
				sh '''
				# If we are within docker, we need to hack around to get the volume mount path on the host system for our docker runs down below
				if docker inspect `hostname` 2>/dev/null; then
					REAL_PWD=$(echo $PWD | sed "s|$AGENT_WORKDIR|$JENKINS_HOME_VOL_SRC|")
				else
					REAL_PWD=$PWD
				fi
				docker run --rm -v $REAL_PWD:/app -w /app $UV_IMAGE bash -c "uv run --locked --extra dev ruff check src tests && uv run --locked --extra dev black --check src tests"
				'''
			}
		}
		stage('Test') {
			steps {
				sh '''
				# If we are within docker, we need to hack around to get the volume mount path on the host system for our docker runs down below
				if docker inspect `hostname` 2>/dev/null; then
					REAL_PWD=$(echo $PWD | sed "s|$AGENT_WORKDIR|$JENKINS_HOME_VOL_SRC|")
				else
					REAL_PWD=$PWD
				fi
				docker run --rm -v $REAL_PWD:/app -w /app $UV_IMAGE bash -c "uv run --locked --extra dev pytest"
				'''
			}
		}
		stage('Test dashboards (Node)') {
			steps {
				sh '''
				# If we are within docker, we need to hack around to get the volume mount path on the host system for our docker runs down below
				if docker inspect `hostname` 2>/dev/null; then
					REAL_PWD=$(echo $PWD | sed "s|$AGENT_WORKDIR|$JENKINS_HOME_VOL_SRC|")
				else
					REAL_PWD=$PWD
				fi
				docker run --rm -v $REAL_PWD:/app -w /app $NODE_IMAGE node --test tests/test_dashboard_time_sync.cjs
				'''
			}
		}
		stage('Build') {
			steps {
				sh '''
				# If we are within docker, we need to hack around to get the volume mount path on the host system for our docker runs down below
				if docker inspect `hostname` 2>/dev/null; then
					REAL_PWD=$(echo $PWD | sed "s|$AGENT_WORKDIR|$JENKINS_HOME_VOL_SRC|")
				else
					REAL_PWD=$PWD
				fi
				docker run --rm -v $REAL_PWD:/app -w /app $UV_IMAGE bash -c "uv build"
				'''
			}
		}
		stage('Prep buildx') {
				steps {
						script {
								env.BUILDX_BUILDER = getBuildxBuilder();
						}
				}
		}
		stage('Check pypi version') {
			when { branch 'master' }
			steps {
				script {
					def status = sh (
						script: "curl -s -o /dev/null -w '%{http_code}' https://pypi.org/pypi/grafit/${PACKAGE_VERSION}/json",
						returnStdout: true
					).trim();
					if (status != '200' && status != '404') {
						error("PyPI version check returned HTTP ${status}")
					}
					VERSION_PUBLISHED = (status == '200');
					echo(VERSION_PUBLISHED ? "v${PACKAGE_VERSION} already on PyPI, skipping publish" : "v${PACKAGE_VERSION} not on PyPI yet")
				}
			}
		}
		stage('Publish pypi package') {
			when {
				allOf {
					branch 'master'
					expression { !VERSION_PUBLISHED }
				}
			}
			environment {
				UV_PUBLISH_TOKEN = credentials('pypi_token')
			}
			steps {
				sh '''
				# If we are within docker, we need to hack around to get the volume mount path on the host system for our docker runs down below
				if docker inspect `hostname` 2>/dev/null; then
					REAL_PWD=$(echo $PWD | sed "s|$AGENT_WORKDIR|$JENKINS_HOME_VOL_SRC|")
				else
					REAL_PWD=$PWD
				fi
				docker run --rm -v $REAL_PWD:/app -w /app -e UV_PUBLISH_TOKEN $UV_IMAGE bash -c "uv publish --check-url https://pypi.org/simple/"
				'''
			}
		}
        stage('Sync github repo') {
            when { branch 'master' }
            steps {
                ghSync()
            }
        }
	}
	post {
		always {
			sh "sudo rm -rf ./dist"
			sh "docker buildx stop \$BUILDX_BUILDER || true"
			sh "docker buildx rm \$BUILDX_BUILDER || true"
		}
	}
}
