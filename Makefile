.PHONY: all bbcp

all: bbcp

bbcp:
	$(MAKE) -C vendor/bbcp/src
