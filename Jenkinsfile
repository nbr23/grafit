pipeline {
	agent any

	options {
		ansiColor('xterm')
		disableConcurrentBuilds()
	}

	environment {
		UV_IMAGE = 'ghcr.io/astral-sh/uv:python3.13-trixie-slim'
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
		stage('Publish pypi package') {
			when { branch 'master' }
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
